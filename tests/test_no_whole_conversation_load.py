"""A conversation is never materialized whole (2026-12-15 OOM regression).

The server was OOM-killed when a skill review's LLM call published a context
gauge for the pseudo-agent ``package-reviewer``: the gauge fell back to the
whole transcript of a 13 GB conversation. These tests pin the rules that
replaced every whole-conversation read: ephemeral helper calls publish no
gauge, gauges and contexts read bounded tails, rewrites are streamed, and
ConversationStore exposes no whole-transcript loader at all.
"""

import json
import time
import uuid
from types import SimpleNamespace

import pytest

from core.conversation_store import ConversationStore
from core.llm_providers.context_observation import NativeContextObservationMixin
from core.segmented_jsonl import SegmentedJsonl


def _msg(content: str, role: str = "user") -> dict:
    return {"role": role, "content": content, "msg_id": uuid.uuid4().hex[:12],
            "ts": time.time(),
            "source": {"type": "user", "name": "alice", "target_agent": "bot"}}


def _lines(path) -> int:
    return sum(1 for _ in path.open(encoding="utf-8")) if path.exists() else 0


def test_store_has_no_whole_transcript_loader():
    assert not hasattr(ConversationStore, "load")
    assert not hasattr(ConversationStore, "load_transcript_for_agent")
    assert not hasattr(ConversationStore, "_scan_transcript")


def test_replace_dicts_writes_each_row_before_reading_the_next(tmp_path):
    log = SegmentedJsonl(tmp_path / "t.jsonl", max_rows=3)
    staging = log.segment_dir.with_name(log.segment_dir.name + ".tmp")
    on_disk_when_yielding = []

    def rows():
        for i in range(8):
            on_disk_when_yielding.append(
                sum(_lines(p) for p in staging.glob("*.jsonl")))
            yield {"seq": i + 1, "role": "user", "content": f"r{i}"}

    log.replace_dicts(rows())

    # Rows go to disk while the source is still being read: once a segment
    # rotates, its rows are flushed before the next row is requested. The
    # last row is requested with the first two segments (6 rows) on disk.
    assert on_disk_when_yielding == sorted(on_disk_when_yielding)
    assert on_disk_when_yielding[-1] == 6
    assert [r["content"] for r in log.iter_rows()] == [f"r{i}" for i in range(8)]
    assert len(log.iter_paths()) == 3
    assert not staging.exists()


def test_replace_dicts_failure_keeps_the_live_stream(tmp_path):
    log = SegmentedJsonl(tmp_path / "t.jsonl", max_rows=3)
    log.append_dicts([{"seq": 1, "role": "user", "content": "keep"}])

    def broken():
        yield {"seq": 1, "role": "user", "content": "new"}
        raise RuntimeError("source failed")

    with pytest.raises(RuntimeError):
        log.replace_dicts(broken())

    assert [r["content"] for r in log.iter_rows()] == ["keep"]
    assert not log.segment_dir.with_name(log.segment_dir.name + ".tmp").exists()


def test_rewrite_streams_and_discards_staging_when_nothing_changes(tmp_path):
    log = SegmentedJsonl(tmp_path / "t.jsonl", max_rows=2)
    log.append_dicts([{"seq": i, "role": "user", "content": f"c{i}"}
                      for i in range(1, 6)])
    before = sorted(p.name for p in log.iter_paths())

    assert log.rewrite(lambda row: row) == 0
    assert sorted(p.name for p in log.iter_paths()) == before
    assert not log.segment_dir.with_name(log.segment_dir.name + ".tmp").exists()

    def transform(row):
        if row["seq"] == 2:
            return None
        row["content"] = row["content"].upper()
        return row

    assert log.rewrite(transform) == 5
    assert [r["content"] for r in log.iter_rows()] == ["C1", "C3", "C4", "C5"]


def test_msg_id_at_display_index_and_readable_by(tmp_path):
    store = ConversationStore(store_dir=str(tmp_path / "conversations"))
    cid = "no-full-load-idx"
    store.save(cid, [], user_id="alice")
    ids = []
    for i in range(5):
        msg = _msg(f"m{i}")
        ids.append(msg["msg_id"])
        store.append_message(cid, msg, agent_name="bot", user_id="alice")

    assert store.msg_id_at_display_index(cid, 0) == ids[0]
    assert store.msg_id_at_display_index(cid, 3) == ids[3]
    assert store.msg_id_at_display_index(cid, 5) == ""
    assert store.msg_id_at_display_index(cid, -1) == ""

    assert store.readable_by(cid, "alice")
    assert store.readable_by(cid, "")
    assert not store.readable_by(cid, "bob")
    assert not store.readable_by("missing-conversation", "alice")


class _Observer(NativeContextObservationMixin):
    provider = "openai"

    def __init__(self):
        self.published = []

    def publish_observed_context_usage(self, conversation_id, agent_name, **_kw):
        self.published.append((conversation_id, agent_name))


def _response():
    return SimpleNamespace(tokens_in=1200, cache_read_tokens=0,
                           cache_creation_tokens=0, input_usage_native=True)


def test_ephemeral_helper_call_publishes_no_context_gauge():
    observer = _Observer()
    observer._record_response_context_usage(
        _response(), call_conversation_id="c1",
        call_agent_name="package-reviewer", call_ephemeral_stream=True)
    assert observer.published == []

    observer._record_response_context_usage(
        _response(), call_conversation_id="c1", call_agent_name="GameDev")
    assert observer.published == [("c1", "GameDev")]


class _TailOnlyStore:
    """Any read other than the bounded ones fails the test."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def load_agent_context(self, cid, agent):
        self.calls.append(("agent_context", cid, agent))
        return None

    def load_transcript_tail_for_agent(self, cid, agent, limit=0):
        self.calls.append(("tail", cid, agent, limit))
        return self.rows

    def __getattr__(self, name):
        raise AssertionError(f"unbounded store read: {name}")


def test_gauge_without_agent_context_reads_a_bounded_tail():
    from tasks.ai import context_usage

    store = _TailOnlyStore([{"role": "user", "content": "x"}])
    assert context_usage._stored_context_messages(
        "c1", "package-reviewer", store) == store.rows
    assert store.calls[-1] == (
        "tail", "c1", "package-reviewer", context_usage._NO_CONTEXT_TAIL_ROWS)


def test_full_context_mode_is_the_compacted_shared_context(monkeypatch):
    from core.handlers import spawn_agents

    rows = [{"role": "user", "content": "summary", "source": {"type": "user"}},
            {"role": "assistant", "content": "recent",
             "source": {"type": "agent", "name": "bot"}}]

    class _CompactedOnly:
        calls = []

        def readable_by(self, cid, user_id):
            return True

        def load_compacted_shared_for_agent(self, cid, agent):
            self.calls.append((cid, agent))
            return rows

        def __getattr__(self, name):
            raise AssertionError(f"unbounded store read: {name}")

    fake = _CompactedOnly()
    monkeypatch.setattr(ConversationStore, "instance", classmethod(lambda cls: fake))
    messages = spawn_agents.resolve_context_messages("full", "c1", "alice")
    assert fake.calls == [("c1", "")]
    assert [m["content"] for m in messages] == ["summary", "recent"]


def test_export_streams_windows_without_materializing(tmp_path):
    from tasks.ai.actions._conv_ops import _write_export
    import io

    class _WindowStore:
        def iter_display_windows(self, cid):
            yield 0, [{"role": "user", "content": "a"}]
            yield 1, [{"role": "assistant", "content": "b",
                       "source": {"name": "bot"}}]

        def __getattr__(self, name):
            raise AssertionError(f"unbounded store read: {name}")

    out = io.StringIO()
    _write_export(_WindowStore(), "c1234567", "json", out)
    assert [m["content"] for m in json.loads(out.getvalue())] == ["a", "b"]

    out = io.StringIO()
    _write_export(_WindowStore(), "c1234567", "markdown", out)
    assert "## ASSISTANT (bot)" in out.getvalue()


def test_claude_code_export_groups_children_from_a_stream():
    from tasks.ai.actions._conv_tags_export import _iter_claude_code_lines

    stream = iter([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok", "msg_id": "a1"},
        {"role": "thinking", "content": "hmm", "parent_message_id": "a1"},
        {"role": "tool_call", "tool_call_id": "t1", "name": "read",
         "arguments": {"p": 1}, "parent_message_id": "a1"},
        {"role": "tool", "tool_call_id": "t1", "content": "res"},
    ])
    lines = [json.loads(line) for line in _iter_claude_code_lines(stream)]
    assert [line["type"] for line in lines] == ["human", "assistant", "tool_result"]
    blocks = lines[1]["message"]["content"]
    assert [b["type"] for b in blocks] == ["text", "thinking", "tool_use"]
