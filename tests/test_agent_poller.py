from tests._transcript import transcript
import hashlib
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from tasks.ai.agent_loop import AgentLoopTask
from tasks.ai.agent_poller import AgentPollerMixin


def test_poll_without_a_wake_reason_does_not_prepare_context():
    poller = AgentPollerMixin()
    poller._prepare_agent_context = MagicMock()

    assert poller._build_poll_context("conv", [], scheduled_reasons=[]) is None
    poller._prepare_agent_context.assert_not_called()


def test_checkpoint_cleanup_runs_in_background(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = []

    def cleanup_old(days=30):
        calls.append(days)
        started.set()
        release.wait(timeout=5.0)
        finished.set()
        return 0

    monkeypatch.setattr(
        "core.checkpoint.CheckpointManager.cleanup_old",
        staticmethod(cleanup_old),
    )

    poller = AgentPollerMixin()
    t0 = time.monotonic()
    poller._maybe_cleanup_checkpoints_async()
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert elapsed_ms < 50.0
    assert started.wait(timeout=1.0)
    assert calls == [30]

    poller._maybe_cleanup_checkpoints_async()
    assert calls == [30]

    release.set()
    assert finished.wait(timeout=1.0)
    for _ in range(100):
        if not getattr(poller, "_checkpoint_cleanup_running", False):
            break
        time.sleep(0.01)
    assert getattr(poller, "_checkpoint_cleanup_running", False) is False


# ── Per-agent delivery while another agent keeps the conversation active ──


@pytest.fixture
def poller_env(tmp_path, monkeypatch):
    from core.conversation_store import ConversationStore
    from core.poll_scheduler import PollScheduler
    monkeypatch.setattr("core.paths.POLL_SCHEDULE_FILE", tmp_path / "schedule.json")
    ConversationStore.reset()
    PollScheduler.reset()
    yield
    ConversationStore.reset()
    PollScheduler.reset()


def _active_task(cid, active_agents):
    """An AgentLoopTask whose conversation is held active by `active_agents`."""
    from core.conversation_store import ConversationStore
    ConversationStore.instance().save(
        cid, [{"role": "assistant", "content": "working"}],
        user_id="testuser")
    task = AgentLoopTask({
        "conversation_store": True,
        "system_prompt": "You are helpful.",
        "api_key": "test-key",
        "provider": "openai",
    })
    task._last_task_watchdog = time.time()
    task._last_thought_watchdog = time.time()
    task._active_lock = threading.RLock()
    task._active_conversations = (
        {cid: len(active_agents)} if active_agents else {})
    task._active_contexts_lock = threading.RLock()
    task._active_turns = {
        f"{cid}:{agent}": {"conversation_id": cid, "agent_name": agent}
        for agent in active_agents
    }
    task._active_contexts = {}
    task._active_thoughts = set()
    task._conv_gen_lock = threading.RLock()
    task._conv_generation = {}
    task._poller_wake = threading.Event()
    task._redirect_external_mcp_wake = MagicMock(return_value=False)

    def _fake_context(_cid, _messages, scheduled_reasons=None, **_kw):
        return {"active_agent_name":
                task._extract_agent_from_reasons(scheduled_reasons) or ""}

    task._build_poll_context = MagicMock(side_effect=_fake_context)
    return task


def _schedule(cid, key, reason, *, queued_work=True):
    from core.poll_scheduler import PollScheduler
    if queued_work and "::pending::" in key:
        from core.agent_inbox_store import AgentInboxStore
        target = AgentPollerMixin()._scheduled_entry_target(
            cid, {"key": key, "reason": reason})
        if target:
            # Routing tests model a delivery nudge with actual queued work.
            AgentInboxStore.instance().enqueue(cid, target, {
                "role": "user", "content": "queued work",
                "msg_id": "queued-" + target, "ts": 1.0,
            }, "inbox:delegate_message")
    PollScheduler.instance().schedule(
        cid, time.time() - 1, key=key, reason=reason, user_id="testuser")


@pytest.mark.parametrize("fresh", ["none", "human", "reminder"])
def test_deferred_inbox_nudge_respects_unread_stop_limit(poller_env, fresh):
    from core import agent_inbox
    from core.pending_queue import PendingQueue
    cid = "unread_stop_" + fresh
    task = _active_task(cid, ["assistant"])
    key = f"{cid}::pending::assistant"
    _schedule(cid, key, "[delegate_reply] queued result for assistant")
    assert _poll(task, cid) == []
    agent_inbox._store().set_notice_state(cid, "assistant", unread_turns=3)
    if fresh == "human":
        PendingQueue.for_agent(cid, "assistant").enqueue({
            "role": "user", "content": "Fresh user input", "msg_id": "human",
            "ts": time.time(), "source": {"type": "user", "name": "testuser"}}, "http")
    elif fresh == "reminder":
        _schedule(cid, f"{cid}::continuation::fresh",
                  "[scheduled:assistant] [continuation] new actual reminder")
    task._active_turns.clear()
    task._active_conversations.clear()
    # Make the deferred wake due again without changing its identity.
    from core.poll_scheduler import PollScheduler
    scheduler = PollScheduler.instance()
    with scheduler._lock:
        for entry in scheduler._schedules.values():
            entry["recheck_at"] = time.time() - 1
    threads = _poll(task, cid)
    assert len(threads) == (0 if fresh == "none" else 1)


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("work", [
    "absent", "read", "catch_up", "notified_catch_up", "pending", "notified", "human",
])
def test_delivery_nudge_requires_work_that_is_still_unread(poller_env, active, work):
    from core import agent_inbox
    from core.pending_queue import PendingQueue

    cid = f"nudge_{active}_{work}"
    task = _active_task(cid, ["claude"] if active else [])
    _schedule(cid, f"{cid}::pending::claude", "[delegate_reply] queued result for claude",
              queued_work=False)
    message = {"role": "user", "msg_id": "work", "ts": time.time(),
               "content": "actual work", "source": {"type": "user", "name": "testuser"}}
    if work == "human":
        PendingQueue.for_agent(cid, "claude").enqueue(message, "http")
    elif work != "absent":
        kind = "catch_up" if "catch_up" in work else "delegate_message"
        if kind == "catch_up":
            agent_inbox._store().enqueue(cid, "claude", message, "inbox:catch_up")
        else:
            assert agent_inbox.enqueue_item(cid, "claude", message, kind, "assistant")
        if work == "read":
            assert "actual work" in agent_inbox.read_inbox(cid, "claude")
        elif work == "notified":
            assert agent_inbox.take_notice(cid, "claude")
        elif work == "notified_catch_up":
            agent_inbox._store().mark_notified(cid, "claude", 999999)

    threads = _poll(task, cid)
    actionable = work in {"pending", "notified", "human"}
    assert len(threads) == int(actionable and not active)
    assert len(_remaining(cid)) == int(actionable and active)
    if not actionable:
        task._build_poll_context.assert_not_called()
    if "catch_up" in work:
        assert agent_inbox.read_inbox(cid, "claude").startswith("No unread items.")


def test_completed_delivery_nudge_does_not_discard_an_explicit_continuation(poller_env):
    cid = "stale_nudge_with_plan"
    task = _active_task(cid, [])
    _schedule(cid, f"{cid}::pending::claude", "[delegate_reply] queued result for claude",
              queued_work=False)
    _schedule(cid, f"{cid}::continuation::plan", "[scheduled:claude] [continuation] finish the fix")

    assert len(_poll(task, cid)) == 1
    assert task._build_poll_context.call_args.kwargs["scheduled_reasons"] == [
        "[scheduled:claude] [continuation] finish the fix"]
    assert _remaining(cid) == []


@pytest.mark.parametrize("work", ["absent", "read_during_prepare", "catch_up", "pending", "human"])
def test_delivery_poll_context_rechecks_work_after_preparation(poller_env, work):
    from core import agent_inbox
    from core.pending_queue import PendingQueue

    cid = "prepare_race_" + work
    task = _active_task(cid, [])
    message = {"role": "user", "msg_id": "work", "ts": time.time(),
               "content": "actual work", "source": {"type": "user", "name": "testuser"}}
    if work == "human":
        PendingQueue.for_agent(cid, "claude").enqueue(message, "http")
    elif work != "absent":
        kind = "catch_up" if work == "catch_up" else "delegate_message"
        if kind == "catch_up":
            agent_inbox._store().enqueue(cid, "claude", message, "inbox:catch_up")
        else:
            assert agent_inbox.enqueue_item(cid, "claude", message, kind, "assistant")

    def prepare(*args, **kwargs):
        if work == "read_during_prepare":
            agent_inbox.read_inbox(cid, "claude")
        return {"messages": [], "active_agent_name": "claude"}

    task._prepare_agent_context = prepare
    task._build_poll_checkin = MagicMock(return_value="delivery nudge")
    task._persist_scheduled_wakeup = MagicMock(side_effect=AssertionError(
        "a delivery nudge must not manufacture new work"))
    ctx = AgentPollerMixin._build_poll_context(
        task, cid, [], scheduled_reasons=[
            "[scheduled:claude] [delegate_reply] queued result for claude"])

    if work in {"pending", "human"}:
        assert ctx is not None
        if work == "pending":
            assert "Call read_inbox() NOW" in ctx["messages"][-1].content
    else:
        assert ctx is None


def _poll(task, cid):
    """Run one poll pass; return the poll worker threads it would start."""
    real_thread = threading.Thread

    def thread(*args, **kwargs):
        if kwargs.get("name") == f"agent-poll-{cid[:8]}":
            return MagicMock()
        return real_thread(*args, **kwargs)

    with patch("tasks.ai.agent_poller.threading.Thread", side_effect=thread) as thread_cls:
        task._poll_once()
    return [
        call for call in thread_cls.call_args_list
        if call.kwargs.get("name") == f"agent-poll-{cid[:8]}"
    ]


def _remaining(cid):
    from core.poll_scheduler import PollScheduler
    return [entry for entry in PollScheduler.instance().list_all()
            if entry.get("conversation_id") == cid]


def _reason_digest(reason):
    return hashlib.sha1(reason.encode("utf-8", "ignore"),
                        usedforsecurity=False).hexdigest()[:8]


def test_deferred_wakes_batch_persistence_outside_activity_lock(poller_env, monkeypatch):
    from core.poll_scheduler import PollScheduler

    cid = "batch_deferred"
    task = _active_task(cid, ["assistant", "claude"])
    for agent in ("assistant", "claude"):
        _schedule(cid, f"{cid}::pending::{agent}", f"[pending] wake {agent}")
    scheduler = PollScheduler.instance()
    save = scheduler._save
    saves = []

    def checked_save():
        assert not task._active_lock._is_owned(), "disk I/O under activity lock"
        saves.append(True)
        save()

    monkeypatch.setattr(scheduler, "_save", checked_save)
    assert _poll(task, cid) == []
    assert len(_remaining(cid)) == 2
    assert len(saves) == 2  # due removal, then one batch for both deferrals


def test_cancel_between_activity_decision_and_persistence_wins(poller_env, monkeypatch):
    from core.poll_scheduler import PollScheduler

    cid = "cancel_deferred"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::pending::assistant", "[pending] wake assistant")
    scheduler = PollScheduler.instance()
    reschedule = scheduler.reschedule_due

    def cancel_first(retries):
        scheduler.cancel_for_conversation(cid)
        return reschedule(retries)

    monkeypatch.setattr(scheduler, "reschedule_due", cancel_first)
    assert _poll(task, cid) == []
    assert _remaining(cid) == []


@pytest.mark.parametrize("active_agents", [[], ["assistant"]])
@pytest.mark.parametrize("reason", [
    "[delegate_reply] queued result for claude",
    "[pending] wake claude",
    "[pending] 1 queued msg(s) after idle",
])
def test_queued_wake_for_idle_agent_starts_while_another_agent_is_active(
        poller_env, reason, active_agents):
    """Idle B receives its wake regardless of the conversation's activity."""
    cid = "starved_delivery"
    task = _active_task(cid, active_agents)
    _schedule(cid, f"{cid}::pending::claude", reason)

    threads = _poll(task, cid)

    assert len(threads) == 1
    ctx = threads[0].kwargs["args"][0]
    assert ctx["_gen_key"] == f"{cid}:claude"
    reasons = task._build_poll_context.call_args.kwargs["scheduled_reasons"]
    assert task._extract_agent_from_reasons(reasons) == "claude"
    assert reasons == [f"[scheduled:claude] {reason}"]
    task._redirect_external_mcp_wake.assert_called_once_with(cid, reasons)
    assert _remaining(cid) == []


def test_queued_wake_for_active_agent_stays_deferred_without_duplicate(
        poller_env):
    """A still-active target keeps its stable per-agent key and reason."""
    cid = "busy_target"
    task = _active_task(cid, ["assistant", "claude"])
    reason = "[delegate_reply] queued result for claude"
    _schedule(cid, f"{cid}::pending::claude", reason)

    assert _poll(task, cid) == []

    remaining = _remaining(cid)
    assert len(remaining) == 1
    assert remaining[0]["key"] == f"{cid}::pending::claude"
    assert remaining[0]["reason"] == reason
    assert remaining[0]["user_id"] == "testuser"
    assert 8 <= remaining[0]["recheck_at"] - time.time() <= 11


def test_active_check_matches_pending_key_case_insensitively(poller_env):
    """wake_agent lowercases the key; the active turn keeps canonical case."""
    cid = "case_target"
    task = _active_task(cid, ["assistant", "Wiki"])
    _schedule(cid, f"{cid}::pending::wiki", "[agent_msg] Wiki")

    assert _poll(task, cid) == []
    assert [e["key"] for e in _remaining(cid)] == [f"{cid}::pending::wiki"]


@pytest.mark.parametrize("reason", [
    "[delegate_reply] queued result for claude",
    "[pending] wake claude",
])
def test_rekeyed_pending_entry_recovers_target_from_reason(poller_env, reason):
    """A deferred retry re-keyed with a reason digest still names its agent."""
    cid = "rekeyed_target"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::pending::{_reason_digest(reason)}", reason)

    threads = _poll(task, cid)

    assert len(threads) == 1
    assert threads[0].kwargs["args"][0]["_gen_key"] == f"{cid}:claude"
    assert _remaining(cid) == []


def test_digest_suffix_is_not_mistaken_for_an_agent(poller_env):
    """An untargeted re-keyed retry keeps the generic deferral behavior."""
    cid = "digest_only"
    task = _active_task(cid, ["assistant"])
    reason = "[pending] 1 queued msg(s) after idle"
    _schedule(cid, f"{cid}::pending::{_reason_digest(reason)}", reason)

    assert _poll(task, cid) == []

    remaining = _remaining(cid)
    assert len(remaining) == 1
    assert remaining[0]["key"] == f"{cid}::pending::{_reason_digest(reason)}"
    assert remaining[0]["reason"] == reason


def test_untargeted_wake_still_defers_while_conversation_active(poller_env):
    cid = "generic_wake"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::external-wakeup", "check an external job")

    assert _poll(task, cid) == []

    remaining = _remaining(cid)
    assert len(remaining) == 1
    assert remaining[0]["key"] == (
        f"{cid}::pending::{_reason_digest('check an external job')}")
    assert remaining[0]["reason"] == "check an external job"


def test_continuation_for_active_target_is_delivered_once(poller_env):
    from core import agent_inbox
    from core.pending_queue import PendingQueue

    cid = "continuation_ack"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] finish the fix")

    assert _poll(task, cid) == []
    assert _remaining(cid) == []
    assert len(agent_inbox.unread_items(cid, "assistant")) == 1
    assert _poll(task, cid) == []
    items = agent_inbox.unread_items(cid, "assistant")
    assert len(items) == 1
    message = items[0].payload
    assert "[continuation] finish the fix" in message["content"]
    assert message["source"] == {
        "type": "scheduled_wakeup", "target_agent": "assistant"}
    assert message["msg_id"] and message["ts"]
    assert message["_already_persisted"] is True
    assert message["_inbox_kind"] == "continuation"
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    assert PendingQueue.for_agent(cid, "claude").peek_count() == 0
    from core.conversation_store import ConversationStore
    persisted = [m for m in transcript(ConversationStore.instance(), cid)
                 if m.get("msg_id") == message["msg_id"]]
    assert len(persisted) == 1


def test_due_reminder_reaches_active_context_without_duplicate_persistence(poller_env):
    from core.pending_queue import PendingQueue
    from tasks.ai.agent_emitter import StreamEmitter

    cid = "wake_drain"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, cid, "[scheduled:assistant] inspect the finished job")
    assert _poll(task, cid) == []

    emitter = StreamEmitter(cid, MagicMock(), {
        "active_agent_name": "assistant", "user_id": "testuser",
    }, task, f"{cid}:assistant", 0)
    messages = []
    append = MagicMock()
    emitter.drain_pending(messages, append, 1)
    # The running turn gets the notice, never the reminder itself.
    from core import agent_inbox
    assert messages == []
    (notice,), _ = append.call_args
    assert notice.content.startswith("[PawFlow inbox: ACTION REQUIRED]")
    assert "inspect the finished job" not in notice.content
    read = agent_inbox.read_inbox(cid, "assistant")
    assert "inspect the finished job" in read
    assert "deadline has already passed" in read
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0


def test_active_wake_survives_pending_queue_cache_reset(poller_env):
    from core.pending_queue import PendingQueue

    cid = "wake_durable"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] inspect durable output")
    assert _poll(task, cid) == []
    PendingQueue.drop_cache()
    from core import agent_inbox
    items = agent_inbox.unread_items(cid, "assistant")
    assert len(items) == 1
    assert "inspect durable output" in items[0].payload["content"]


def test_active_wake_delivery_failure_keeps_original_schedule(poller_env, monkeypatch):
    cid = "wake_retry"
    task = _active_task(cid, ["assistant"])
    reason = "[scheduled:assistant] [continuation] retry delivery"
    key = f"{cid}::continuation::deadbeef"
    _schedule(cid, key, reason)
    monkeypatch.setattr(task, "_persist_scheduled_wakeup",
                        MagicMock(side_effect=OSError("unavailable")))
    assert _poll(task, cid) == []
    remaining = _remaining(cid)
    assert len(remaining) == 1
    assert remaining[0]["key"] == key
    assert remaining[0]["reason"] == reason


def test_active_external_wake_uses_runtime_router(poller_env):
    from core.pending_queue import PendingQueue

    cid = "external_active_wake"
    task = _active_task(cid, ["assistant"])
    task._redirect_external_mcp_wake.return_value = True
    reason = "[scheduled:assistant] [continuation] finish externally"
    _schedule(cid, f"{cid}::continuation::deadbeef", reason)
    assert _poll(task, cid) == []
    task._redirect_external_mcp_wake.assert_called_once_with(cid, [reason])
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0


@pytest.mark.parametrize("change", ["cancel", "replace", "conversation", "next_poll"])
@pytest.mark.parametrize("external", [False, True])
def test_invalidated_due_claim_cannot_deliver_to_active_agent(
        poller_env, monkeypatch, change, external):
    from core.pending_queue import PendingQueue
    from core.poll_scheduler import PollScheduler

    cid = "stale_active_wake"
    task = _active_task(cid, ["assistant"])
    task._redirect_external_mcp_wake.return_value = external
    key = f"{cid}::continuation::old"
    _schedule(cid, key, "[scheduled:assistant] [continuation] obsolete plan")
    scheduler = PollScheduler.instance()
    deliver = task._queue_active_scheduled_wakeup
    persist = MagicMock()
    monkeypatch.setattr(task, "_persist_scheduled_wakeup", persist)

    def invalidate_then_deliver(*args):
        if change == "cancel":
            assert scheduler.cancel(key)
        elif change == "conversation":
            assert scheduler.cancel_for_conversation(cid) == 1
        elif change == "replace":
            scheduler.schedule(cid, time.time() + 60, key=key, reason="replacement")
        else:
            scheduler.get_due()
        return deliver(*args)

    monkeypatch.setattr(task, "_queue_active_scheduled_wakeup", invalidate_then_deliver)
    assert _poll(task, cid) == []
    persist.assert_not_called()
    task._redirect_external_mcp_wake.assert_not_called()
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    if change == "replace":
        assert scheduler.get(key)["reason"] == "replacement"
    else:
        assert _remaining(cid) == []


@pytest.mark.parametrize("cutoff_key", ["last_force_stop_at", "last_force_stop_at:assistant"])
def test_force_stop_before_active_wake_delivery_cancels_it(poller_env, monkeypatch, cutoff_key):
    from core.conversation_store import ConversationStore
    from core.pending_queue import PendingQueue

    cid = "cancel_active_wake"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] cancelled plan")
    deliver = task._queue_active_scheduled_wakeup

    def stop_then_deliver(*args):
        ConversationStore.instance().set_extra(cid, cutoff_key, time.time())
        return deliver(*args)

    monkeypatch.setattr(task, "_queue_active_scheduled_wakeup", stop_then_deliver)
    assert _poll(task, cid) == []
    assert _remaining(cid) == []
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0


def test_active_wake_arriving_after_worker_exit_starts_a_rescue(poller_env, monkeypatch):
    from core.pending_queue import PendingQueue

    cid = "wake_exit_race"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] finish after exit")
    deliver = task._queue_active_scheduled_wakeup

    def exit_then_deliver(*args):
        task._active_turns.clear()
        task._active_conversations.clear()
        return deliver(*args)

    monkeypatch.setattr(task, "_queue_active_scheduled_wakeup", exit_then_deliver)
    assert _poll(task, cid) == []
    from core import agent_inbox
    assert PendingQueue.for_agent(cid, "assistant").drain() == []
    assert len(agent_inbox.unread_items(cid, "assistant")) == 1
    assert [e["key"] for e in _remaining(cid)] == [f"{cid}::pending::assistant"]
    assert len(_poll(task, cid)) == 1


def test_force_stop_during_wake_persistence_is_not_an_error(poller_env, monkeypatch, caplog):
    from core.conversation_store import ConversationStore
    from core.pending_queue import PendingQueue
    from core.poll_scheduler import PollScheduler

    cid = "wake_persist_stop"
    task = _active_task(cid, ["assistant"])
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] cancelled during persistence")
    persist = task._persist_scheduled_wakeup

    def persist_then_stop(*args, **kwargs):
        message = persist(*args, **kwargs)
        ConversationStore.instance().set_extra(cid, "last_force_stop_at", time.time())
        PollScheduler.instance().cancel_for_conversation(cid)
        return message

    monkeypatch.setattr(task, "_persist_scheduled_wakeup", persist_then_stop)
    assert _poll(task, cid) == []
    assert _remaining(cid) == []
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


def test_active_wake_arriving_after_final_drain_is_rescued_on_idle(poller_env):
    from core import agent_inbox
    from core.pending_queue import PendingQueue

    cid = "wake_final_drain_race"
    task = _active_task(cid, ["assistant"])

    def finish_without_another_drain(*args):
        _schedule(cid, f"{cid}::continuation::deadbeef",
                  "[scheduled:assistant] [continuation] finish after drain")
        assert _poll(task, cid) == []

    task._streaming_agent_loop_inner = finish_without_another_drain
    task._is_current_generation = lambda *args: True
    task._streaming_agent_loop({
        "active_agent_name": "assistant", "user_id": "testuser",
        "_gen_key": f"{cid}:assistant", "_generation": 0,
    }, cid, MagicMock())
    # Stored in the inbox, never announced: the idle wake carries its notice.
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    assert len(agent_inbox.unread_items(cid, "assistant")) == 1
    assert agent_inbox.peek_notice(cid, "assistant", only_new=True)[0]
    assert [e["key"] for e in _remaining(cid)] == [f"{cid}::pending::assistant"]


def test_continuation_during_final_response_runs_again_with_its_plan(poller_env, monkeypatch):
    import json

    from core import FlowFile
    from core import agent_inbox
    from core.llm_client import LLMClient, LLMResponse
    from core.pending_queue import PendingQueue

    cid = "wake_during_response"
    task = _active_task(cid, ["assistant"])
    from core.conversation_store import ConversationStore
    ConversationStore.instance().set_extra(cid, "conv_agents", {
        "assistant": {"definition": "assistant", "params": {"name": "assistant"}},
    })
    ConversationStore.instance().save_agent_context(cid, "assistant", [])
    client = LLMClient(provider="openai", config={"api_key": "test-key"})
    monkeypatch.setattr(task, "_resolve_agent_client",
                        lambda *args, **kwargs: (client, "test-llm", None))
    task._maybe_generate_title = lambda *args: None
    task._maybe_poke_stalled_plan = lambda *args: None
    task._is_current_generation = lambda *args: True
    ff = FlowFile(json.dumps({
        "conversation_id": cid, "target_agent": "assistant",
        "message": "Work until the check is due",
    }).encode())
    ff.set_attribute("http.auth.principal", "testuser")
    ctx = task._prepare_agent_context(ff, preloaded_messages=[])
    ctx.update(active_agent_name="assistant", _gen_key=f"{cid}:assistant", _generation=0)
    seen = []
    read = []

    def complete(_client, messages, *args, **kwargs):
        seen.append([m.content for m in messages if m.role == "user"])
        if len(seen) == 1:
            _schedule(cid, f"{cid}::continuation::deadbeef",
                      "[scheduled:assistant] [continuation] inspect REDkit output")
            assert _poll(task, cid) == []
            return LLMResponse(content="Continuation scheduled; stopping now.",
                               finish_reason="stop", model="test-model")
        # The agent obeys the notice: what its read_inbox call would return.
        if any(str(text).startswith("[PawFlow inbox: ACTION REQUIRED]")
               for text in seen[-1]):
            read.append(agent_inbox.read_inbox(cid, "assistant"))
        # No assert in here: the loop reports a raising provider as an LLM
        # error, so a failed check only surfaced when its text happened to
        # look transient and triggered a third call.
        return LLMResponse(content="The due check is handled.",
                           finish_reason="stop", model="test-model")

    monkeypatch.setattr(LLMClient, "complete_stream", complete)
    monkeypatch.setattr(LLMClient, "complete", complete)
    with patch("threading.Timer"):
        task._streaming_agent_loop_inner(ctx, cid, MagicMock())
    assert len(seen) == 2
    assert not any("inspect REDkit output" in str(text) for text in seen[1])
    assert any("Work until the check is due" in str(text) for text in seen[1])
    assert len(read) == 1 and "inspect REDkit output" in read[0]
    assert agent_inbox.unread_items(cid, "assistant") == []
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    assert not ctx.get("_retrigger_after_done")


@pytest.mark.parametrize("active_agents", [[], ["assistant"]])
def test_multiple_idle_targets_are_not_collapsed_into_one_wake(poller_env, active_agents):
    """Two idle targets due together: one starts, the other is held, not lost."""
    cid = "two_targets"
    task = _active_task(cid, active_agents)
    _schedule(cid, f"{cid}::pending::claude",
              "[delegate_reply] queued result for claude")
    _schedule(cid, f"{cid}::pending::gemini",
              "[delegate_reply] queued result for gemini")

    threads = _poll(task, cid)

    assert len(threads) == 1
    started = threads[0].kwargs["args"][0]["_gen_key"].split(":", 1)[1]
    held = "gemini" if started == "claude" else "claude"
    remaining = _remaining(cid)
    assert len(remaining) == 1
    assert remaining[0]["key"] == f"{cid}::pending::{held}"
    assert remaining[0]["reason"] == f"[delegate_reply] queued result for {held}"
    assert remaining[0]["recheck_at"] <= time.time()
    assert task._poller_wake.is_set()

    # The held target starts on the very next pass.
    task._poller_wake.clear()
    threads = _poll(task, cid)
    assert len(threads) == 1
    assert threads[0].kwargs["args"][0]["_gen_key"] == f"{cid}:{held}"
    assert _remaining(cid) == []


@pytest.fixture
def held_context_op():
    held = []

    def hold(task, cid, agent):
        assert task._acquire_context_op(cid, agent, timeout=0.0)
        held.append((task, cid, agent))

    yield hold
    for task, cid, agent in held:
        task._release_context_op(cid, agent)


def test_wake_for_agent_under_context_op_is_deferred(poller_env, held_context_op):
    """A compact on the idle target must not race a turn it would break.

    The compact deletes the agent's CLI session dir when it finishes; a turn
    woken meanwhile spawned into that dir and failed on `cd` (2026-09-29).
    """
    cid = "compacting_target"
    task = _active_task(cid, [])
    held_context_op(task, cid, "claude")
    reason = "[pending] 14 queued msg(s) after interrupted turn"
    _schedule(cid, f"{cid}::pending::claude", reason)
    _schedule(cid, f"{cid}::pending::gemini",
              "[delegate_reply] queued result for gemini")

    threads = _poll(task, cid)

    assert [t.kwargs["args"][0]["_gen_key"] for t in threads] == [f"{cid}:gemini"]
    remaining = _remaining(cid)
    assert [e["key"] for e in remaining] == [f"{cid}::pending::claude"]
    assert remaining[0]["reason"] == reason
    assert 8 <= remaining[0]["recheck_at"] - time.time() <= 11

    task._release_context_op(cid, "claude")
    from core.poll_scheduler import PollScheduler
    PollScheduler.instance().schedule(
        cid, time.time() - 1, key=f"{cid}::pending::claude", reason=reason,
        user_id="testuser")
    threads = _poll(task, cid)
    assert [t.kwargs["args"][0]["_gen_key"] for t in threads] == [f"{cid}:claude"]


def test_whole_conversation_context_op_defers_every_wake(
        poller_env, held_context_op):
    cid = "compacting_all"
    task = _active_task(cid, [])
    held_context_op(task, cid, "")
    _schedule(cid, f"{cid}::pending::claude", "[pending] wake claude")
    _schedule(cid, f"{cid}::external-wakeup", "check an external job")

    assert _poll(task, cid) == []
    assert len(_remaining(cid)) == 2


def test_continuation_for_agent_under_context_op_is_not_queued(
        poller_env, held_context_op):
    """Queued as an active wake, nothing would drain it if the agent was idle."""
    from core.pending_queue import PendingQueue

    cid = "compacting_continuation"
    task = _active_task(cid, [])
    held_context_op(task, cid, "assistant")
    _schedule(cid, f"{cid}::continuation::deadbeef",
              "[scheduled:assistant] [continuation] finish the fix")

    assert _poll(task, cid) == []
    assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
    assert [e["key"] for e in _remaining(cid)] == [
        f"{cid}::continuation::deadbeef"]


def test_scheduled_entry_target_extraction(poller_env):
    poller = AgentPollerMixin()
    cid = "target_extraction"

    def target(key, reason):
        return poller._scheduled_entry_target(
            cid, {"key": key, "reason": reason})

    assert target(f"{cid}::pending::claude", "[bg-tool] CC result") == "claude"
    assert target(f"{cid}::pending::0badf00d",
                  "[delegate_reply] queued result for claude") == "claude"
    assert target(f"{cid}::pending::0badf00d", "[pending] wake claude") == "claude"
    assert target(f"{cid}::pending::0badf00d",
                  "[pending] 1 queued msg(s) after idle") == ""
    assert target(f"{cid}::pending::", "[pending] wake default") == ""
    assert target(f"{cid}::pending::0badf00d",
                  "[delegate_reply] queued result for default") == ""
    assert target(f"{cid}::continuation::deadbeef",
                  "[scheduled:agent.v2] [continuation] finish") == "agent.v2"
    assert target(f"{cid}::external-wakeup", "check an external job") == ""


@pytest.mark.parametrize("change", ["cancel", "replace", "conversation", "next_poll"])
@pytest.mark.parametrize("keep_other", [False, True])
def test_idle_reminder_invalidated_during_existence_check_is_not_delivered(
        poller_env, monkeypatch, change, keep_other):
    from core.conversation_store import ConversationStore
    from core.poll_scheduler import PollScheduler

    cid = "idle_cancel_during_load"
    task = _active_task(cid, [])
    key = f"{cid}::continuation::old"
    _schedule(cid, key, "[scheduled:assistant] obsolete plan")
    if keep_other:
        _schedule(cid, f"{cid}::continuation::keep", "[scheduled:assistant] keep plan")
    scheduler = PollScheduler.instance()
    store = ConversationStore.instance()
    exists = store.exists

    def invalidate_during_check(*args, **kwargs):
        result = exists(*args, **kwargs)
        if sys._getframe(1).f_code.co_name != "_poll_once":
            return result
        if change == "cancel":
            assert scheduler.cancel(key)
        elif change == "replace":
            scheduler.schedule(cid, time.time() + 60, key=key, reason="replacement")
        elif change == "conversation":
            assert scheduler.cancel_for_conversation(cid) == 1 + int(keep_other)
        else:
            scheduler.get_due()
        return result

    monkeypatch.setattr(store, "exists", invalidate_during_check)
    threads = _poll(task, cid)
    if keep_other and change in {"cancel", "replace"}:
        assert len(threads) == 1
        assert task._build_poll_context.call_args.kwargs["scheduled_reasons"] == [
            "[scheduled:assistant] keep plan"]
    else:
        assert threads == []
        task._build_poll_context.assert_not_called()
        task._redirect_external_mcp_wake.assert_not_called()
        assert cid not in task._active_conversations
    if change == "replace":
        assert scheduler.get(key)["reason"] == "replacement"


@pytest.mark.parametrize("mode", ["active_local", "active_external", "idle_local", "idle_external"])
def test_cancel_does_not_report_success_after_reminder_delivery_starts(
        poller_env, monkeypatch, mode):
    from core.poll_scheduler import PollScheduler
    from core.pending_queue import PendingQueue

    # One inbox per mode: an unread notice left by another mode would
    # (correctly) suppress this mode's announcement.
    cid = f"committed_reminder_{mode}"
    active = mode.startswith("active")
    external = mode.endswith("external")
    task = _active_task(cid, ["assistant"] if active else [])
    key = f"{cid}::continuation::old"
    _schedule(cid, key, "[scheduled:assistant] deliver once")
    scheduler = PollScheduler.instance()
    cancellations = []
    if external:
        task._redirect_external_mcp_wake = (
            AgentPollerMixin._redirect_external_mcp_wake.__get__(task))
        monkeypatch.setattr("core.conv_agent_config.get_agent_config",
                            lambda *args: {"runtime_kind": "external_mcp"})
        route = MagicMock(return_value=("external_mcp", True))
        monkeypatch.setattr(
            "services.external_agent_runtime_router.route_external_agent_prompt", route)
    method = "_persist_scheduled_wakeup" if active or external else "_build_poll_context"
    deliver = getattr(task, method)

    def cancel_during_delivery(*args, **kwargs):
        cancellations.append(scheduler.cancel(key))
        return deliver(*args, **kwargs)

    monkeypatch.setattr(task, method, cancel_during_delivery)
    threads = _poll(task, cid)
    assert cancellations == [False]
    assert len(threads) == int(not active and not external)
    if external:
        route.assert_called_once()
    elif active:
        from core import agent_inbox
        assert PendingQueue.for_agent(cid, "assistant").peek_count() == 0
        assert len(agent_inbox.unread_items(cid, "assistant")) == 1


def test_cancel_at_active_queue_handoff_cannot_report_success(poller_env, monkeypatch):
    from core.pending_queue import PendingQueue
    from core.poll_scheduler import PollScheduler

    cid = "cancel_at_queue_handoff"
    task = _active_task(cid, ["assistant"])
    key = f"{cid}::continuation::old"
    _schedule(cid, key, "[scheduled:assistant] deliver once")
    queue = PendingQueue.for_agent(cid, "assistant")
    enqueue = queue.enqueue
    cancellations = []

    def cancel_then_enqueue(*args, **kwargs):
        cancellations.append(PollScheduler.instance().cancel(key))
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(queue, "enqueue", cancel_then_enqueue)
    assert _poll(task, cid) == []
    assert cancellations == [False]
    # The active wake is an inbox item, stored through the same queue.
    from core import agent_inbox
    assert len(agent_inbox.unread_items(cid, "assistant")) == 1


@pytest.mark.parametrize("routed", [True, False])
def test_external_mcp_wake_is_an_inbox_item_behind_its_notice(
        poller_env, monkeypatch, routed):
    # The raw wake text made the published client poll get_context_updates.
    from core import agent_inbox
    cid = f"external_wake_notice_{routed}"
    task = _active_task(cid, [])
    task._redirect_external_mcp_wake = (
        AgentPollerMixin._redirect_external_mcp_wake.__get__(task))
    monkeypatch.setattr("core.conv_agent_config.get_agent_config",
                        lambda *args: {"runtime_kind": "external_mcp"})
    route = MagicMock(return_value=("external_mcp", routed))
    monkeypatch.setattr(
        "services.external_agent_runtime_router.route_external_agent_prompt", route)

    assert task._redirect_external_mcp_wake(
        cid, ["[scheduled:assistant] resume the build"])

    prompt = route.call_args.args[2]
    assert prompt.startswith("[PawFlow inbox: ACTION REQUIRED]")
    assert "resume the build" not in prompt
    items = agent_inbox.unread_items(cid, "assistant")
    assert len(items) == 1
    assert "resume the build" in items[0].payload["content"]
    # Only a delivered notice is recorded; a failed paste is delivered later.
    pending_notice = agent_inbox.peek_notice(cid, "assistant", only_new=True)[0]
    assert bool(pending_notice) is (not routed)


@pytest.mark.parametrize("routed", [True, False])
def test_external_mcp_nudge_wake_stores_no_item_but_notifies(
        poller_env, monkeypatch, routed):
    # "[delegate_reply] queued result for X" announces an item that is
    # already unread in the same inbox; storing the nudge only duplicated
    # it as a 93-char wake row on every delivery.
    from core import agent_inbox
    cid = f"external_wake_nudge_{routed}"
    task = _active_task(cid, [])
    task._redirect_external_mcp_wake = (
        AgentPollerMixin._redirect_external_mcp_wake.__get__(task))
    monkeypatch.setattr("core.conv_agent_config.get_agent_config",
                        lambda *args: {"runtime_kind": "external_mcp"})
    route = MagicMock(return_value=("external_mcp", routed))
    monkeypatch.setattr(
        "services.external_agent_runtime_router.route_external_agent_prompt", route)
    # "[pending] wake X" names its agent only through the pending key, not
    # the reason text; the nudge test relies on active_resources (manage_
    # resource) for the first call's identity fallback.
    from core.conversation_store import ConversationStore
    ConversationStore.instance().set_extra(
        cid, "active_resources", {"agent": "assistant"})
    from core.llm_client import stamp_message
    agent_inbox.enqueue_item(
        cid, "assistant",
        stamp_message({"role": "user", "content": "GD3's answer"}, cid),
        "delegate_reply", "GameDev3")

    assert task._redirect_external_mcp_wake(
        cid, ["[delegate_reply] queued result for assistant"])
    assert task._redirect_external_mcp_wake(
        cid, ["[pending] wake assistant"])

    items = agent_inbox.unread_items(cid, "assistant")
    assert [(i.source, "GD3's answer" in i.payload["content"])
            for i in items] == [("inbox:delegate_reply", True)]
    prompt = route.call_args.args[2]
    assert prompt.startswith("[PawFlow inbox: ACTION REQUIRED]")
    assert "delegate reply from GameDev3" in prompt
    pending_notice = agent_inbox.peek_notice(cid, "assistant", only_new=True)[0]
    assert bool(pending_notice) is (not routed)


def test_busy_external_mcp_agent_gets_one_notice_until_it_reads(
        poller_env, monkeypatch):
    """Arrivals behind an unread notice are not re-announced.

    A busy Agy terminal received one notice per delegate message, each one
    line longer than the last (20 notices for 20 messages).
    """
    from core import agent_inbox
    from core.llm_client import stamp_message
    cid = "external_busy_notice"
    task = _active_task(cid, [])
    task._redirect_external_mcp_wake = (
        AgentPollerMixin._redirect_external_mcp_wake.__get__(task))
    monkeypatch.setattr("core.conv_agent_config.get_agent_config",
                        lambda *args: {"runtime_kind": "external_mcp"})
    route = MagicMock(return_value=("external_mcp", True))
    monkeypatch.setattr(
        "services.external_agent_runtime_router.route_external_agent_prompt", route)
    # The nudge names its agent through active_resources (see the test above).
    from core.conversation_store import ConversationStore
    ConversationStore.instance().set_extra(
        cid, "active_resources", {"agent": "assistant"})

    for index in range(5):
        agent_inbox.enqueue_item(
            cid, "assistant",
            stamp_message({"role": "user", "content": f"msg {index}"}, cid),
            "delegate_message", "GameDev2")
        assert task._redirect_external_mcp_wake(
            cid, ["[delegate_reply] queued result for assistant"])

    assert route.call_count == 1
    assert "1 unread item:" in route.call_args.args[2]
    read = agent_inbox.read_inbox(cid, "assistant")
    assert all(f"msg {index}" in read for index in range(5))

    agent_inbox.enqueue_item(
        cid, "assistant",
        stamp_message({"role": "user", "content": "after the read"}, cid),
        "delegate_message", "GameDev2")
    assert task._redirect_external_mcp_wake(
        cid, ["[delegate_reply] queued result for assistant"])
    assert route.call_count == 2
    assert "1 unread item:" in route.call_args.args[2]


def test_external_mcp_timer_wake_still_stores_its_item(poller_env,
                                                       monkeypatch):
    # A scheduled reminder is itself data; it must stay an inbox item.
    from core import agent_inbox
    cid = "external_wake_timer"
    task = _active_task(cid, [])
    task._redirect_external_mcp_wake = (
        AgentPollerMixin._redirect_external_mcp_wake.__get__(task))
    monkeypatch.setattr("core.conv_agent_config.get_agent_config",
                        lambda *args: {"runtime_kind": "external_mcp"})
    monkeypatch.setattr(
        "services.external_agent_runtime_router.route_external_agent_prompt",
        MagicMock(return_value=("external_mcp", True)))

    assert task._redirect_external_mcp_wake(
        cid, ["[scheduled:assistant] 09:00 daily standup"])

    items = agent_inbox.unread_items(cid, "assistant")
    assert len(items) == 1
    assert "09:00 daily standup" in items[0].payload["content"]
    assert agent_inbox.peek_notice(cid, "assistant", only_new=True)[0] == ""


def test_wake_stores_own_item_classification():
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[pending] wake GameDev9"])
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[delegate_reply] queued result for GameDev9"])
    # submit_or_queue nudges, bare and behind every tag shape
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[scheduled_wakeup] queued for GameDev9"])
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[scheduled:GameDev9] [delegate_reply] queued result for GameDev9"])
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[scheduled:GameDev9] [scheduled_wakeup] queued for GameDev9"])
    assert not AgentPollerMixin._wake_stores_own_item(
        ["[loop] [delegate_message] queued for gamedev9"])
    assert AgentPollerMixin._wake_stores_own_item(
        ["[scheduled:GameDev9] daily 09:00"])
    assert AgentPollerMixin._wake_stores_own_item(
        ["[boot-recovery] 16 pending msg(s)"])
    assert AgentPollerMixin._wake_stores_own_item(
        ["[scheduled:GameDev9] [continuation] Release 337"])
    assert AgentPollerMixin._wake_stores_own_item(
        ["[delegate_reply] queued result for GameDev9",
         "[scheduled:GameDev9] daily 09:00"])

def test_scheduled_entry_target_uses_roster_canonical_name(poller_env):
    from core.conv_agent_config import CONV_AGENTS_KEY
    from core.conversation_store import ConversationStore
    cid = "canonical_target"
    store = ConversationStore.instance()
    store.save(cid, [{"role": "assistant", "content": "hi"}], user_id="u")
    store.set_extra(cid, CONV_AGENTS_KEY, {"Wiki": {"definition": "Wiki"}})

    poller = AgentPollerMixin()
    assert poller._scheduled_entry_target(
        cid, {"key": f"{cid}::pending::wiki", "reason": "[skill-run] x"}
    ) == "Wiki"


def test_digest_shaped_agent_name_keeps_its_target(poller_env):
    from core.conv_agent_config import CONV_AGENTS_KEY
    from core.conversation_store import ConversationStore
    cid = "hex_agent_target"
    agent = "deadbeef"
    task = _active_task(cid, ["assistant"])
    ConversationStore.instance().set_extra(
        cid, CONV_AGENTS_KEY, {agent: {"definition": agent}})
    _schedule(cid, f"{cid}::pending::{agent}", "[bg-tool] result ready")

    threads = _poll(task, cid)

    assert len(threads) == 1
    assert threads[0].kwargs["args"][0]["_gen_key"] == f"{cid}:{agent}"
    assert _remaining(cid) == []


@pytest.mark.parametrize("key_suffix, reason", [
    ("::continuation::c1", "[scheduled:assistant] resume"),
    ("::thought::assistant", "[random_thought] think (assistant)"),
])
def test_due_wake_never_loads_the_full_transcript(
        poller_env, monkeypatch, key_suffix, reason):
    """A wake rebuilds the agent's own context; the transcript can be gigabytes."""
    from core.conversation_store import ConversationStore

    cid = "no_transcript_load"
    task = _active_task(cid, [])
    _schedule(cid, f"{cid}{key_suffix}", reason)
    store = ConversationStore.instance()
    # The store has no whole-transcript loader; a wake must not even walk it.
    assert not hasattr(store, "load")
    monkeypatch.setattr(store, "iter_display_windows", MagicMock(
        side_effect=AssertionError("poller walked the full transcript")))
    with patch("tasks.ai.agent_poller.threading.Thread") as thread_cls:
        task._poll_once()
    workers = [call for call in thread_cls.call_args_list
               if call.kwargs.get("name", "").startswith(("agent-poll-", "agent-thought-"))]
    assert len(workers) == 1
    args = task._build_poll_context.call_args.args
    assert args == (cid, [])


# ── Recurring loops addressed to one agent ──

_LOOP_PROMPT = ("[scheduled:GameDev2] STATUT HORAIRE : envoyer via notify_user un "
                "statut court en francais, sans lui demander de decision")


def _schedule_due_loop(cid, prompt=_LOOP_PROMPT):
    from core.poll_scheduler import PollScheduler
    scheduler = PollScheduler.instance()
    key = scheduler.schedule_loop(cid, 3600, prompt=prompt, user_id="testuser")
    scheduler._schedules[key]["recheck_at"] = time.time() - 1
    return key


def test_loop_reason_names_its_target_agent(poller_env):
    poller = AgentPollerMixin()
    cid = "loop_target"
    reason = f"[loop] {_LOOP_PROMPT[:60]}"
    assert poller._extract_agent_from_reasons([reason]) == "GameDev2"
    assert poller._scheduled_entry_target(
        cid, {"key": f"loop::{cid}::abc123", "reason": reason}) == "GameDev2"


def test_loop_for_idle_agent_starts_with_full_prompt_while_others_work(poller_env):
    """Other busy agents must not hold a loop addressed to an idle agent."""
    cid = "loop_idle_target"
    task = _active_task(cid, ["GameDev4", "GameDev6"])
    key = _schedule_due_loop(cid)

    threads = _poll(task, cid)

    assert len(threads) == 1
    assert threads[0].kwargs["args"][0]["_gen_key"] == f"{cid}:GameDev2"
    reasons = task._build_poll_context.call_args.kwargs["scheduled_reasons"]
    assert reasons == [f"[loop] {_LOOP_PROMPT}"]
    remaining = _remaining(cid)
    assert [e["key"] for e in remaining] == [key]
    assert remaining[0]["recheck_at"] - time.time() > 3500


def test_loop_for_busy_agent_is_queued_once_with_full_prompt(poller_env, monkeypatch):
    from core.pending_queue import PendingQueue

    cid = "loop_busy_target"
    task = _active_task(cid, ["GameDev2"])
    key = _schedule_due_loop(cid)
    persist = task._persist_scheduled_wakeup
    contents = []

    def capture(conversation_id, agent_name, content, *args, **kwargs):
        contents.append(content)
        return persist(conversation_id, agent_name, content, *args, **kwargs)

    monkeypatch.setattr(task, "_persist_scheduled_wakeup", capture)
    monkeypatch.setattr("tasks.ai.agent_loop.AgentLoopTask.wake_agent", MagicMock())

    assert _poll(task, cid) == []

    from core import agent_inbox
    (item,) = agent_inbox.unread_items(cid, "GameDev2")
    assert _LOOP_PROMPT in item.payload["content"]
    assert PendingQueue.for_agent(cid, "GameDev2").peek_count() == 0
    assert len(contents) == 1 and _LOOP_PROMPT in contents[0]
    remaining = _remaining(cid)
    assert [e["key"] for e in remaining] == [key]
    assert remaining[0]["recheck_at"] - time.time() > 3500


def test_untargeted_loop_deferred_copy_keeps_full_prompt(poller_env):
    from core.poll_scheduler import PollScheduler

    cid = "loop_untargeted"
    prompt = "check the nightly build and report every failing job with its log"
    task = _active_task(cid, ["assistant"])
    _schedule_due_loop(cid, prompt=prompt)

    assert _poll(task, cid) == []
    pending = [e for e in _remaining(cid) if "::pending::" in e["key"]]
    assert len(pending) == 1 and pending[0]["prompt"] == prompt

    task._active_conversations.clear()
    task._active_turns.clear()
    PollScheduler.instance()._schedules[pending[0]["key"]]["recheck_at"] = time.time() - 1
    assert len(_poll(task, cid)) == 1
    reasons = task._build_poll_context.call_args.kwargs["scheduled_reasons"]
    assert reasons == [f"[loop] {prompt}"]


# ── Loops whose prompt is a /command ──


def _poll_running_loop_commands(task):
    """Run one poll pass; loop commands run inline, agent wakes are captured."""
    def thread(*args, **kwargs):
        worker = MagicMock()
        if kwargs.get("name", "").startswith("loop-cmd-"):
            worker.start.side_effect = lambda: kwargs["target"](*kwargs["args"])
        return worker

    with patch("tasks.ai.agent_poller.threading.Thread", side_effect=thread) as thread_cls:
        task._poll_once()
    return [name for name in (call.kwargs.get("name", "")
                              for call in thread_cls.call_args_list)
            if name.startswith(("loop-cmd-", "agent-poll-"))]


def _capture_notifications(monkeypatch):
    events = []
    bus = MagicMock()
    bus.publish_event.side_effect = lambda cid, event, data: events.append((cid, event, data))
    monkeypatch.setattr(
        "core.conversation_event_bus.ConversationEventBus.instance", lambda: bus)
    return events


def test_command_loop_runs_its_command_instead_of_waking_an_agent(
        poller_env, monkeypatch):
    import json
    from core import FlowFile
    from core.conversation_store import ConversationStore

    cid = "loop_command"
    task = _active_task(cid, [])
    ConversationStore.instance().set_extra(
        cid, "active_resources", {"agent": "GameDev2"})
    key = _schedule_due_loop(cid, prompt="/cost")
    calls = []

    def execute(ff):
        calls.append((json.loads(ff.get_content()),
                      ff.get_attribute("http.auth.principal")))
        return [FlowFile(content=json.dumps({"display": "Cost: $1.00"}).encode())]

    monkeypatch.setattr(task, "execute", execute)
    events = _capture_notifications(monkeypatch)

    names = _poll_running_loop_commands(task)

    assert names == [f"loop-cmd-{cid[:8]}"]
    assert calls == [({
        "action": "command", "text": "/cost", "conversation_id": cid,
        "agent_name": "GameDev2", "_inline_response": True,
    }, "testuser")]
    notes = [data for c, event, data in events if event == "notification"]
    assert len(notes) == 1 and notes[0]["content"] == "[loop] /cost\nCost: $1.00"
    task._build_poll_context.assert_not_called()
    remaining = _remaining(cid)
    assert [e["key"] for e in remaining] == [key]
    assert remaining[0]["recheck_at"] - time.time() > 3500


def test_command_loop_failure_is_reported_and_releases_the_loop(
        poller_env, monkeypatch):
    from tasks.ai import agent_poller

    cid = "loop_command_fail"
    task = _active_task(cid, [])
    _schedule_due_loop(cid, prompt="/compact")
    monkeypatch.setattr(task, "execute", MagicMock(side_effect=RuntimeError("boom")))
    events = _capture_notifications(monkeypatch)

    _poll_running_loop_commands(task)

    notes = [data for c, event, data in events if event == "notification"]
    assert notes[0]["content"] == "[loop] /compact\nError: boom"
    assert agent_poller._RUNNING_LOOP_COMMANDS == set()


def test_command_loop_tick_is_skipped_while_its_previous_run_is_busy(
        poller_env, monkeypatch):
    from tasks.ai import agent_poller

    cid = "loop_command_busy"
    task = _active_task(cid, [])
    key = _schedule_due_loop(cid, prompt="/cost")
    monkeypatch.setattr(task, "execute", MagicMock())
    monkeypatch.setattr(agent_poller, "_RUNNING_LOOP_COMMANDS", {key})

    assert _poll_running_loop_commands(task) == []
    task.execute.assert_not_called()


@pytest.mark.parametrize("loop_seconds", [0, 3600])
def test_add_schedule_with_agent_targets_that_agent(poller_env, loop_seconds):
    import json
    from core import FlowFile
    from core.conversation_store import ConversationStore
    from tasks.ai.actions.scheduling import _handle_scheduling

    cid = "ui_schedule_target"
    body = {"action": "add_schedule", "conversation_id": cid,
            "at": "20260101000000", "reason": "status", "agent": "GameDev2"}
    if loop_seconds:
        body["loop_seconds"] = loop_seconds
    task = AgentLoopTask({"conversation_store": True, "api_key": "test-key"})
    _handle_scheduling(task, "add_schedule", body, ConversationStore.instance(),
                       "testuser", FlowFile(content=json.dumps(body).encode()))

    [entry] = _remaining(cid)
    assert AgentPollerMixin()._scheduled_entry_target(cid, entry) == "GameDev2"


def test_entry_key_kind_reads_the_suffix_after_the_conversation_id():
    from tasks.ai.agent_poller import _entry_key_kind
    sub = "parent::task::t_1"
    assert _entry_key_kind(sub, f"{sub}::continuation::ab12") == "::continuation::ab12"
    assert _entry_key_kind("parent", "parent::task::t_1") == "::task::t_1"
    assert _entry_key_kind("parent", "other::thought::x") == "other::thought::x"


def test_flash_continuation_is_not_taken_for_a_task_wake(poller_env):
    """schedule_continuation from a flash agent in its finished sub-conv.

    Its key carries the sub-conv's ``::task::`` marker. It used to enter the
    task branch, try to create the sub-conversation without an owner and
    abort the whole poll pass with ValueError.
    """
    from core.conversation_store import ConversationStore
    parent = "flash_cont_parent"
    task = _active_task(parent, [])
    sub = f"{parent}::task::9dc21c3f"
    key = f"{sub}::continuation::deadbeef"
    _schedule(sub, key, "[scheduled:GameDev3::flash::audit] [continuation] verify")

    assert _poll(task, sub) == []
    store = ConversationStore.instance()
    assert not store.exists(key)
    assert not store.exists(sub)
    assert _remaining(sub) == []


def test_task_wake_without_parent_owner_is_dropped_not_raised(poller_env):
    from core.conversation_store import ConversationStore
    cid = "ghost_parent"
    task = _active_task("other_conv", [])
    key = f"{cid}::task::t_ghost"
    _schedule(cid, key, "[agent_task:t_ghost] auto-reschedule (claude)")

    assert _poll(task, cid) == []
    assert not ConversationStore.instance().exists(key)
