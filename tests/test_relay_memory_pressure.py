"""What a relay under memory pressure loses first, and what its log view keeps."""

import builtins
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import fs_common

DESKTOP = ROOT / "pawflow-relay-desktop"


@pytest.mark.parametrize("in_container", [True, False])
def test_command_is_the_oom_victim_only_inside_a_container(monkeypatch, in_container):
    written = {}

    class Score(io.StringIO):
        def close(self):
            written["score"] = self.getvalue()
            super().close()

    def fake_open(path, *args, **kwargs):
        written["path"] = path
        return Score()

    monkeypatch.setattr(fs_common.os.path, "exists", lambda path: in_container)
    monkeypatch.setattr(builtins, "open", fake_open)
    fs_common.prefer_as_oom_victim(SimpleNamespace(pid=42))
    monkeypatch.undo()
    assert written == (
        {"path": "/proc/42/oom_score_adj", "score": "500"} if in_container else {})


def test_a_command_that_already_exited_is_ignored(monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(fs_common.os.path, "exists", lambda path: True)
    monkeypatch.setattr(builtins, "open", missing)
    fs_common.prefer_as_oom_victim(SimpleNamespace(pid=42))


def test_both_command_paths_mark_their_process():
    common = (ROOT / "tools" / "fs_common.py").read_text(encoding="utf-8")
    streaming = (ROOT / "tools" / "fs_exec.py").read_text(encoding="utf-8")
    assert "    prefer_as_oom_victim(proc)\n    register_inflight_proc" in common
    assert "    prefer_as_oom_victim(proc)\n" in streaming


def test_desktop_log_view_keeps_only_the_latest_entries():
    renderer = (DESKTOP / "src" / "renderer.js").read_text(encoding="utf-8")
    start = renderer.index("const MAX_LOG_ENTRIES")
    source = renderer[start:renderer.index("function setSelected")]
    script = """
const nodes = [];
const logs = {
  childNodes: nodes, scrollHeight: 0,
  append: node => { node.remove = () => nodes.shift(); nodes.push(node); },
  get firstChild() { return nodes[0]; },
};
const $ = () => logs;
const document = { createTextNode: text => ({ text }) };
""" + source + """
for (let i = 0; i < 2500; i += 1) appendLog('relay', `line ${i}\\n`);
console.log(JSON.stringify([nodes.length, nodes[0].text, nodes[nodes.length - 1].text]));
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                            timeout=60, check=True)
    count, first, last = json.loads(result.stdout)
    assert count == 2000
    assert first.endswith("[relay] line 500\n")
    assert last.endswith("[relay] line 2499\n")


def test_desktop_log_file_keeps_the_previous_one_when_full():
    main = (DESKTOP / "src" / "main.js").read_text(encoding="utf-8")
    body = main[main.index("function appendLogToFile"):main.index("function appendLog(name")]
    assert "fs.renameSync(target, `${target}.1`)" in body
    assert "rmSync" not in body
