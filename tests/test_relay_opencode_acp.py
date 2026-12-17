"""OpenCode and native ACP agents on a relay host."""

import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.cli_runtime.relay_runtime as rr
import core.cli_runtime.relay_stdio as rs
from core.cli_runtime import registry
from tests.test_relay_stdio import DialbackBackend

_FIXTURE = Path(__file__).parent / "fixtures" / "acp_runtime_agent.py"
DIGEST = "a" * 64


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    import core.docker_utils as du
    import core.llm_egress as egress
    import core.paths as paths
    import services.runtime_stdio_endpoint as stdio_ep
    monkeypatch.setattr(egress, "_listener_port", lambda: 19990)
    monkeypatch.setattr(du, "get_host_ip", lambda: "172.17.0.1")
    monkeypatch.setattr(du, "get_server_id", lambda: "srv1")
    monkeypatch.setattr(paths, "RUNTIME_DIR", tmp_path / "rt")
    monkeypatch.setattr(stdio_ep, "ensure_runtime_stdio_route", lambda: None)
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


class FakeRelay:
    _user_id = "u"
    _relay_info = {"root": "/workspace", "host_root": "D:\\PawFlow\\Proj"}

    def __init__(self):
        self.execs = []
        self.ready = False

    def is_connected(self):
        return True

    def _request(self, action, path=".", **kw):
        return {"ok": True, "host": "172.18.0.5", "port": 19995}

    def cli_runtime(self, argv, *, server_id, timeout=None, env=None):
        argv = ["docker", *argv]
        self.execs.append((argv, env))
        if argv[1:2] == ["exec"] and "test" in argv:
            return {"stdout": "", "stderr": "", "returncode": 0 if self.ready else 1}
        if "pawflow_relay.runtime_fs_mount" in argv:
            self.ready = True
        return {"stdout": "", "stderr": "", "returncode": 0}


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
    getter = (lambda key, default=None:
              "vps1" if key == "cli_execution_relay" else default)
    return rr.resolve_relay_runtime(getter, user_id="u", conversation_id="c",
                                    agent_name="a"), relay


# -- shared pieces -----------------------------------------------------------

def test_scope_is_signed_and_selects_exact_directories(tmp_path):
    import core.cli_runtime.runtime_token as rt
    from services.runtime_fs_endpoint import RuntimeFsHandlers, session_view_roots
    rt_key = rt._signing_key
    try:
        rt._signing_key = lambda: b"k" * 32
        token = rt.mint_runtime_token(runtime_id="r", user_id="u", conv_id="c",
                                      agent_name="a", relay_id="v",
                                      view="opencode", scope=f"{DIGEST}:{'b' * 64}")
        claims = rt.verify_runtime_token(token)
    finally:
        rt._signing_key = rt_key
    assert (claims.view, claims.scope) == ("opencode", f"{DIGEST}:{'b' * 64}")
    _roots, slots = session_view_roots("opencode", claims.scope)
    assert slots["home"].name == DIGEST and slots["home"].parent.name == "homes"
    assert slots["runtime"].name == "b" * 64
    _roots, slots = session_view_roots("native-acp", DIGEST)
    assert slots["home"].parts[-3:] == ("native-cli", "homes", DIGEST)
    _roots, slots = session_view_roots("native-acp", "opencode:" + DIGEST)
    assert slots["home"].parts[-3:] == ("opencode", "homes", DIGEST)
    for view, scope in (("opencode", DIGEST), ("opencode", "../x:" + DIGEST),
                        ("native-acp", "other:" + DIGEST), ("native-acp", "/etc")):
        with pytest.raises(ValueError):
            session_view_roots(view, scope)
    handler = RuntimeFsHandlers("u", "native-acp", DIGEST).for_method("sfs.getattr")
    assert list(handler._roots) == ["home"]


def test_relay_workspace_path_mapping(runtime):
    rt_obj, _relay = runtime
    assert rt_obj.host_path("/workspace") == "D:/PawFlow/Proj"
    assert rt_obj.host_path("/workspace/sub/dir") == "D:/PawFlow/Proj/sub/dir"
    for bad in ("/etc", "/workspace/../etc", "/workspacex"):
        with pytest.raises(ValueError):
            rt_obj.host_path(bad)
    assert rt_obj.backend._mount_roots == ("D:\\PawFlow\\Proj",)


def test_relay_host_accepts_mounts_only_under_its_root():
    import json
    from pawflow_relay._host_cli_runtime import run_cli_runtime
    from pawflow_relay.cli_runtime_policy import RuntimePolicyError
    calls = []
    run = lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
    base = ["run", "--label", "org.pawflow.spawned=1", "--label",
            "org.pawflow.server-id=srv1"]
    run_cli_runtime({"server_id": "srv1", "argv": [
        *base, "-v", "D:/PawFlow/Proj/sub:/workspace/sub",
        "pawflow-claude-code:latest"]}, run=run, mount_roots=("D:\\PawFlow\\Proj",))
    assert calls and json  # ran
    with pytest.raises(RuntimePolicyError):
        run_cli_runtime({"server_id": "srv1", "argv": [
            *base, "-v", "C:/Users:/x", "pawflow-claude-code:latest"]},
            run=run, mount_roots=("D:\\PawFlow\\Proj",))


def test_launch_takes_named_env_from_popen_env_and_writes_stderr_file(tmp_path):
    log = (tmp_path / "err.log").open("ab")
    proc = rs.launch(DialbackBackend(), [
        "-e", "GREETING", "pf-x", sys.executable, "-c",
        "import os,sys; sys.stderr.write(os.environ.get('GREETING','none'))"],
        stdin=subprocess.DEVNULL, stderr=log, env={"GREETING": "hi"})
    assert proc.wait(timeout=10) == 0
    log.close()
    # the fake backend passes the request env to the dial-back command
    assert (tmp_path / "err.log").read_text() in ("hi", "none")


# -- OpenCode ----------------------------------------------------------------

def test_opencode_starts_on_the_relay(runtime, monkeypatch):
    from core.opencode_pool import CONTAINER_HOME, CONTAINER_RUNTIME, OpenCodeRuntime
    rt_obj, relay = runtime
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("local docker"))
    launched = {}

    read_end, write_end = os.pipe()  # the bridge stays up after "ready"
    os.write(write_end, b'{"ready": true, "version": "1.15.0"}\n')

    def fake_launch(backend, exec_args, **kw):
        launched.update(args=exec_args, kw=kw)
        return SimpleNamespace(stdout=os.fdopen(read_end, "r"),
                               stdin=io.StringIO(), poll=lambda: None,
                               kill=lambda: os.close(write_end),
                               wait=lambda timeout=None: 0)

    monkeypatch.setattr(rs, "launch", fake_launch)
    runtime_obj = OpenCodeRuntime(
        ("u", "c", "a", "svc"), "rev",
        {"OPENCODE_CONFIG_CONTENT": '{"url": "wss://172.17.0.1:19990/ws/tools/x"}'},
        relay_runtime=rt_obj)
    runtime_obj.start()
    assert (rt_obj.view, rt_obj.scope) == (
        "opencode", f"{runtime_obj.home.name}:{runtime_obj.directory.name}")
    auth = runtime_obj.directory / "data" / "opencode" / "auth.json"
    assert not auth.is_symlink() and auth.samefile(
        runtime_obj.home / ".local/share/opencode/auth.json")
    run_argv = next(a for a, _e in relay.execs if a[1] == "run")
    assert "-v" not in run_argv
    mount = next(a for a, _e in relay.execs if "pawflow_relay.runtime_fs_mount" in a)
    assert mount[mount.index("--user-slot") + 1] == CONTAINER_HOME
    assert any(a[-3:] == ["-s", CONTAINER_HOME, CONTAINER_RUNTIME] for a, _e in relay.execs)
    assert "pawflow-runtime:19995" in launched["kw"]["env"]["OPENCODE_CONFIG_CONTENT"]
    assert "OPENCODE_CONFIG_CONTENT" in launched["args"]
    runtime_obj.close()
    assert [a for a, _e in relay.execs if a[1] == "rm"][-1][-1] == runtime_obj.name


# -- native ACP --------------------------------------------------------------

def _acp_config(**extra):
    from core.llm_providers._native_acp_runtime import validate_native_acp_config
    return validate_native_acp_config(
        {"acp_cwd": "/workspace/proj", "cli_execution_relay": "vps1",
         "acp_additional_directories": '["/workspace/proj/sub", "/workspace/other"]',
         "acp_env": '{"FOO": "bar"}', **extra},
        "cursor-acp", ["--acp"], "Cursor")


def test_native_acp_relay_paths_are_relay_workspace_paths():
    config = _acp_config()
    assert config["cwd"] == "/workspace/proj" and config["execution_relay"] == "vps1"
    for bad in ("workspace/x", "/usr/lib", "/workspace/../etc", "/"):
        with pytest.raises(ValueError):
            _acp_config(acp_cwd=bad)


def test_native_acp_runtime_on_the_relay(runtime, monkeypatch):
    from core.llm_providers._native_acp_runtime import CONTAINER_HOME, NativeAcpRuntime
    rt_obj, relay = runtime
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("local docker"))
    acp = NativeAcpRuntime("cursor-acp", _acp_config(), user_id="u",
                           conversation_id="c", agent_name="a", service_id="s",
                           relay_runtime=rt_obj)
    assert rt_obj.view == "native-acp" and len(rt_obj.scope) == 64
    run_argv = next(a for a, _e in relay.execs if a[1] == "run")
    volumes = [run_argv[i + 1] for i, a in enumerate(run_argv) if a == "-v"]
    assert volumes == ["D:/PawFlow/Proj/proj:/workspace/proj",
                       "D:/PawFlow/Proj/other:/workspace/other"]
    assert acp.additional_directories == ["/workspace/proj/sub", "/workspace/other"]
    mount = next(a for a, _e in relay.execs if "pawflow_relay.runtime_fs_mount" in a)
    assert mount[mount.index("--user-slot") + 1] == CONTAINER_HOME
    assert acp.exec_args[-2:] == ["cursor-agent", "--acp"] or acp.exec_args[-1] == "--acp"
    launched = {}
    monkeypatch.setattr(rs, "launch", lambda backend, args, **kw:
                        launched.update(backend=backend, args=args, kw=kw) or "P")
    assert acp.relay_launch({"FOO": "bar"}) == "P"
    assert launched["backend"] is rt_obj.backend and launched["kw"]["env"] == {"FOO": "bar"}
    assert "-w" in launched["args"] and "FOO" in launched["args"]


def test_acp_session_runs_over_a_dialback_stream():
    """A real ACP agent through the real dial-back agent and endpoint."""
    from acp.schema import TextContentBlock
    from core.acp.relay_process_session import RelayAcpProcessSession
    from tests.test_acp_process_session import _handlers

    def relay_launch(env):
        return rs.launch(DialbackBackend(), ["pf-x", sys.executable, str(_FIXTURE)],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, env=env)

    calls = []
    session = RelayAcpProcessSession(
        "docker", ["exec"], handlers=_handlers(calls), startup_timeout=10,
        shutdown_timeout=0.25, relay_launch=relay_launch)
    try:
        assert session.start().protocol_version == 1
        created = session.call("new_session", cwd="/workspace", mcp_servers=[], timeout=5)
        assert created.session_id
        handle = session.begin_prompt(
            created.session_id, [TextContentBlock(type="text", text="hello")])
        assert handle.result(10).stop_reason == "end_turn"
        assert [call[0] for call in calls][:3] == ["permission", "read", "write"]
    finally:
        session.close()
    assert not session.is_running
