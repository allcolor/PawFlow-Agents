"""Webchat terminal of a relay-hosted CLI container."""

import json
from types import SimpleNamespace

import pytest

from pawflow_relay._relay_runtime_tunnel import validate_attach_argv

GOOD = ["docker", "exec", "-it", "--user", "1000:1000", "pf-srv1-cci-ab12",
        "tmux", "attach", "-t", "pawflow"]


def test_attach_argv_accepts_only_the_pawflow_tmux_attach():
    assert validate_attach_argv(GOOD) == GOOD
    agy = GOOD[:9] + ["pawflow-agy"]
    assert validate_attach_argv(agy) == agy


@pytest.mark.parametrize("index,value", [
    (0, "podman"), (1, "run"), (4, "root"), (5, "other-container"),
    (5, "pf-x;rm"), (6, "bash"), (9, "other"),
])
def test_attach_argv_rejects_anything_else(index, value):
    argv = list(GOOD)
    argv[index] = value
    with pytest.raises(ValueError):
        validate_attach_argv(argv)


def test_attach_argv_rejects_extra_args_and_non_lists():
    with pytest.raises(ValueError):
        validate_attach_argv(GOOD + ["x"])
    with pytest.raises(ValueError):
        validate_attach_argv(" ".join(GOOD))


def test_terminal_action_opens_a_relay_host_terminal(monkeypatch):
    from core.cli_runtime import registry
    from core.claude_code_interactive_pool import InteractiveClaudeCodePool
    from tasks.ai.actions._sf_k6 import _handle_sf_k6
    import services.terminal_proxy as tp
    import tasks.ai.actions._sf_k6 as k6
    requests = []

    class Relay:
        def _request(self, action, path=".", **kw):
            requests.append((action, kw))
            return {"session_id": "local_term_1"}

    registry._reset_for_tests()
    registry.bind("pf-srv1-cci-ab12", SimpleNamespace(relay_id="vps1", _relay=Relay()))
    state = SimpleNamespace(name="pf-srv1-cci-ab12", last_used=1.0)
    pool = SimpleNamespace(find_session=lambda *a, **k: state,
                           _user_spec=lambda: "1000:1000")
    monkeypatch.setattr(InteractiveClaudeCodePool, "instance",
                        classmethod(lambda cls: pool))
    registered = {}
    monkeypatch.setattr(tp, "register_terminal",
                        lambda sid, relay_id, **kw: registered.update(
                            sid=sid, relay_id=relay_id, **kw) or "tok")
    monkeypatch.setattr(k6, "_ensure_terminal_routes", lambda ff: None)
    from core.flowfile import FlowFile
    flowfile = FlowFile()
    _handle_sf_k6(None, "open_cc_interactive_terminal", {
        "agent_name": "w", "conversation_id": "c1",
        "provider": "claude-code-interactive"},
        None, "alice", flowfile, (None,) * 6)
    payload = json.loads(flowfile.content)
    registry._reset_for_tests()
    assert payload["ok"] and payload["relay_id"] == "vps1"
    assert requests == [("open_local_terminal",
                         {"cols": 220, "rows": 50, "argv": GOOD})]
    assert registered["sid"] == "local_term_1" and registered["relay_id"] == "vps1"
    assert registered["owner_user_id"] == "alice"
