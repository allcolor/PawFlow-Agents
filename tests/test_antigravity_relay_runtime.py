"""Antigravity containers on a relay host (docs/RELAY_CLI_EXECUTION_PLAN.md)."""

import json
import subprocess
from types import SimpleNamespace

import pytest

import core.cli_runtime.relay_runtime as rr
from core.antigravity_observer_pool import AntigravityObserverPool
from core.cli_runtime import registry


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    import core.antigravity_observer_pool as pool_mod
    import core.docker_utils as du
    import core.llm_egress as egress
    monkeypatch.setattr(egress, "_listener_port", lambda: 19990)
    monkeypatch.setattr(du, "get_host_ip", lambda: "172.17.0.1")
    monkeypatch.setattr(du, "get_server_id", lambda: "srv1")
    monkeypatch.setattr(pool_mod, "get_server_id", lambda: "srv1")
    monkeypatch.setattr(pool_mod._paths, "RUNTIME_DIR", tmp_path)
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


class FakeRelay:
    _user_id = "u"

    def __init__(self):
        self.execs = []
        self.ready = False

    def is_connected(self):
        return True

    def _request(self, action, path=".", **kw):
        assert action == "runtime_listen"
        return {"ok": True, "host": "172.18.0.5", "port": 19995}

    def cli_runtime(self, argv, *, server_id, timeout=None, env=None):
        assert server_id == "srv1"
        argv = ["docker", *argv]
        self.execs.append((argv, env))
        if argv[1:2] == ["exec"] and "test" in argv:
            return {"stdout": "", "stderr": "",
                    "returncode": 0 if self.ready else 1}
        if "pawflow_relay.runtime_fs_mount" in argv:
            self.ready = True
        return {"stdout": "", "stderr": "", "returncode": 0}


def _getter(value):
    return lambda key, default=None: value if key == "cli_execution_relay" else default


@pytest.fixture
def runtime(monkeypatch):
    from core.service_registry import ServiceRegistry
    relay = FakeRelay()
    monkeypatch.setattr(ServiceRegistry, "get_instance", classmethod(
        lambda cls: SimpleNamespace(resolve=lambda *a, **k: relay)))
    import services.runtime_fs_endpoint as ep
    monkeypatch.setattr(ep, "ensure_runtime_fs_route", lambda: None)
    import core.cli_runtime.runtime_token as rt
    monkeypatch.setattr(rt, "_signing_key", lambda: b"k" * 32)
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)
    result = rr.resolve_relay_runtime(
        _getter("vps1"), user_id="u", conversation_id="c", agent_name="a",
        view="antigravity")
    result.prepare()
    return result, relay


def _pool():
    pool = AntigravityObserverPool.__new__(AntigravityObserverPool)
    pool.run_uid, pool.run_gid = "1000", "1000"
    return pool


def test_runtime_token_names_the_antigravity_view(runtime):
    from core.cli_runtime.runtime_token import verify_runtime_token
    rt_obj, _relay = runtime
    claims = verify_runtime_token(rt_obj.token, runtime_id=rt_obj.runtime_id)
    assert claims is not None and claims.view == "antigravity"


def test_spawn_on_a_relay(runtime, monkeypatch):
    """No server mount, tunnel host entry, FUSE device, bound name, exec copy."""
    rt_obj, relay = runtime
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: pytest.fail("no local docker call"))
    name = _pool()._spawn_container(
        user_id="u", conversation_id="c", agent_name="a", intercept=True,
        relay_runtime=rt_obj)
    run_argv = next(a for a, _e in relay.execs if a[1] == "run")
    assert "-v" not in run_argv
    assert "pawflow-runtime:172.18.0.5" in run_argv
    assert "/dev/fuse" in run_argv
    assert registry.backend_for(name) is rt_obj.backend
    mount = next(a for a, _e in relay.execs
                 if "pawflow_relay.runtime_fs_mount" in a)
    assert mount[mount.index("--user-slot") + 1] == "/cc_sessions_host/u"
    assert not any(a[1] == "cp" for a, _e in relay.execs)


def test_later_commands_and_removal_go_to_the_relay(runtime, monkeypatch):
    rt_obj, relay = runtime
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: pytest.fail("no local docker call"))
    pool = _pool()
    name = pool._spawn_container(
        user_id="u", conversation_id="c", agent_name="a", intercept=False,
        relay_runtime=rt_obj)
    state = SimpleNamespace(name=name, last_error="")
    assert pool.send_keys(state, ["Escape"]) is False  # inspect says not running
    assert any(a[1] == "inspect" for a, _e in relay.execs)
    import core.cli_runtime.runtime_token as rt
    released = []
    monkeypatch.setattr(rt, "revoke_runtime", released.append)
    import core.antigravity_observer_pool as pool_mod
    pool_mod._docker(pool_mod.docker_cmd() + ["rm", "-f", name],
                     capture_output=True, timeout=15)
    assert registry.backend_for(name) is None
    assert released == [rt_obj.runtime_id]


def test_failed_session_view_removes_the_container(runtime, monkeypatch):
    rt_obj, relay = runtime
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: pytest.fail("no local docker call"))

    def no_view(name, user_slot):
        raise rr.RelayRuntimeUnavailable("did not come up")

    monkeypatch.setattr(rt_obj, "start_session_view", no_view)
    with pytest.raises(rr.RelayRuntimeUnavailable):
        _pool()._spawn_container(user_id="u", conversation_id="c",
                                 agent_name="a", relay_runtime=rt_obj)
    removed = [a for a, _e in relay.execs if a[1] == "rm"]
    assert removed and removed[-1][-1].startswith("pf-srv1-agyobs-")


def test_mcp_bridge_url_points_at_the_tunnel(runtime, tmp_path):
    rt_obj, _relay = runtime
    written = {}
    client = SimpleNamespace(
        _gemini_acp_mcp_servers=lambda u, c, a: ([{
            "name": "pawflow", "command": "/usr/bin/python3",
            "env": [{"name": "PAWFLOW_TOOL_RELAY_URL",
                     "value": "wss://172.17.0.1:19990/ws/tools/x"}]}], "tok"),
        _gemini_acp_write_settings=lambda workdir, **kw: written.update(kw),
        _gemini_acp_settings_mcp_servers=lambda servers, cwd: {
            s["name"]: {"command": s["command"],
                        "env": {e["name"]: e["value"] for e in s["env"]}}
            for s in servers},
    )
    workdir = tmp_path / "w"
    workdir.mkdir()
    _pool()._write_antigravity_config(
        client, str(workdir), "u", "c", "a", "m", relay_runtime=rt_obj)
    url = "wss://pawflow-runtime:19995/ws/tools/x"
    assert written["mcp_servers"][0]["env"][0]["value"] == url
    config = json.loads((workdir / ".gemini" / "mcp_config.json").read_text())
    assert config["mcpServers"]["pawflow"]["env"]["PAWFLOW_TOOL_RELAY_URL"] == url


def test_session_is_recreated_when_the_execution_relay_changes(monkeypatch):
    monkeypatch.setattr(AntigravityObserverPool, "_egress_signature",
                        staticmethod(lambda client: ""))
    client = SimpleNamespace(
        provider="antigravity-interactive",
        _cfg=lambda key, default="": "vps1" if key == "cli_execution_relay" else default)
    state = SimpleNamespace(egress="", observation_mode="mitm",
                            execution_relay="")
    assert AntigravityObserverPool._session_compatible(state, client) is False
    state.execution_relay = "vps1"
    assert AntigravityObserverPool._session_compatible(state, client) is True


def test_terminal_action_opens_the_relay_host_terminal(monkeypatch):
    import services.terminal_proxy as tp
    import tasks.ai.actions._sf_k6 as k6
    from core.flowfile import FlowFile
    requests = []

    class Relay:
        def _request(self, action, path=".", **kw):
            requests.append((action, kw))
            return {"session_id": "local_term_2"}

    registry.bind("pf-srv1-agyobs-ab12",
                  SimpleNamespace(relay_id="vps1", _relay=Relay()))
    state = SimpleNamespace(name="pf-srv1-agyobs-ab12", log_path="")
    pool = SimpleNamespace(find_session=lambda **k: state,
                           _user_spec=lambda: "1000:1000")
    monkeypatch.setattr(AntigravityObserverPool, "instance",
                        classmethod(lambda cls: pool))
    monkeypatch.setattr(tp, "register_terminal", lambda *a, **k: "tok")
    monkeypatch.setattr(k6, "_ensure_terminal_routes", lambda ff: None)
    flowfile = FlowFile()
    k6._handle_sf_k6(None, "open_antigravity_interactive_terminal", {
        "agent_name": "w", "conversation_id": "c1", "service_id": "agy"},
        None, "alice", flowfile, (None,) * 6)
    payload = json.loads(flowfile.content)
    assert payload["ok"] and payload["relay_id"] == "vps1"
    assert requests == [("open_local_terminal", {
        "cols": 220, "rows": 50,
        "argv": ["docker", "exec", "-it", "--user", "1000:1000",
                 "pf-srv1-agyobs-ab12", "tmux", "attach", "-t",
                 "pawflow-agy"]})]
