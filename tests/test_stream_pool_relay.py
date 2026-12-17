"""Stream-provider pool containers on a relay host (claude -p, codex, gemini)."""

import subprocess
from types import SimpleNamespace

import pytest

import core.cli_runtime.relay_runtime as rr
import core.cli_runtime.relay_stdio as rs
from core.cli_runtime import registry


@pytest.fixture(autouse=True)
def env(monkeypatch):
    import core.docker_utils as du
    import core.llm_egress as egress
    monkeypatch.setattr(egress, "_listener_port", lambda: 19990)
    monkeypatch.setattr(du, "get_host_ip", lambda: "172.17.0.1")
    monkeypatch.setattr(du, "get_server_id", lambda: "srv1")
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
    result = rr.resolve_relay_runtime(getter, user_id="u", conversation_id="c",
                                      agent_name="a")
    return result, relay


@pytest.fixture
def no_local_docker(monkeypatch):
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: pytest.fail("no local docker call"))
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: pytest.fail("no local docker Popen"))


def _cc_pool():
    from core.claude_code_pool import ClaudeCodePool
    return _pool(ClaudeCodePool)


def _pool(cls):
    pool = cls.__new__(cls)
    pool._active, pool._ready = {}, {}
    import threading
    pool._lock = threading.Lock()
    pool._reaper_started = True
    pool.image = "pawflow-claude-code:latest"
    pool.max_containers, pool.prewarm_count = 5, 0
    pool.cpu_limit, pool.memory_limit = "2", "4g"
    pool.run_uid, pool.run_gid = "1000", "1000"
    return pool


@pytest.mark.parametrize("module,cls,prefix", [
    ("core.claude_code_pool", "ClaudeCodePool", "pf-cc-pool-"),
    ("core.codex_pool", "CodexPool", "pf-codex-pool-"),
    ("core.gemini_pool", "GeminiPool", "pf-gemini-pool-"),
])
def test_pool_acquire_on_a_relay(runtime, no_local_docker, module, cls, prefix):
    import importlib
    rt_obj, relay = runtime
    pool = _pool(getattr(importlib.import_module(module), cls))
    name = pool.acquire(relay_runtime=rt_obj)
    assert name in pool._active and name.startswith(prefix)
    run_argv = next(a for a, _e in relay.execs if a[1] == "run")
    assert "-v" not in run_argv
    assert "pawflow-runtime:172.18.0.5" in run_argv and "/dev/fuse" in run_argv
    assert registry.backend_for(name) is rt_obj.backend
    assert rt_obj.backend.runtime is rt_obj
    mount = next(a for a, _e in relay.execs if "pawflow_relay.runtime_fs_mount" in a)
    assert mount[mount.index("--user-slot") + 1] == "/cc_sessions_host/u"
    # Release goes to the relay and revokes the runtime.
    pool.release(name)
    assert [a for a, _e in relay.execs if a[1] == "rm"][-1][-1] == name
    assert registry.backend_for(name) is None


@pytest.mark.parametrize("module,cls,method", [
    ("core.codex_pool", "CodexPool", "exec_codex"),
    ("core.gemini_pool", "GeminiPool", "exec_gemini"),
])
def test_codex_and_gemini_exec_on_a_relay(runtime, no_local_docker, monkeypatch,
                                          module, cls, method):
    import importlib
    rt_obj, _relay = runtime
    pool = _pool(getattr(importlib.import_module(module), cls))
    name = pool.acquire(relay_runtime=rt_obj)
    launched = {}
    monkeypatch.setattr(rs, "launch", lambda backend, exec_args, **kw:
                        launched.update(args=exec_args) or "PROC")
    assert getattr(pool, method)(
        name, "/cc_sessions/u/c/a", ["--acp"],
        extra_env={"OPENAI_BASE_URL": "https://172.17.0.1:19990/v1"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE) == "PROC"
    assert "OPENAI_BASE_URL=https://pawflow-runtime:19995/v1" in launched["args"]


def test_gemini_acp_sessions_send_tunnel_urls(runtime, no_local_docker):
    rt_obj, _relay = runtime
    from core.gemini_pool import GeminiPool
    from core.llm_providers._gemini_acp import _GeminiAcpProtocolMixin
    name = _pool(GeminiPool).acquire(relay_runtime=rt_obj)
    sent = []
    client = SimpleNamespace(_gemini_acp_request=lambda proc, method, params:
                             sent.append((method, params)) or {})
    servers = [{"name": "pawflow", "env": [
        {"name": "PAWFLOW_TOOL_RELAY_URL", "value": "wss://172.17.0.1:19990/ws/tools/x"}]}]
    for proc in (SimpleNamespace(_pf_container=name), SimpleNamespace()):
        _GeminiAcpProtocolMixin._gemini_acp_new_session(client, proc, "/d", servers)
        _GeminiAcpProtocolMixin._gemini_acp_load_session(client, proc, "s", "/d", servers)
    urls = [p["mcpServers"][0]["env"][0]["value"] for _m, p in sent]
    assert urls == ["wss://pawflow-runtime:19995/ws/tools/x"] * 2 + [
        "wss://172.17.0.1:19990/ws/tools/x"] * 2


def test_cc_exec_on_a_relay_is_a_dialback_stream(runtime, no_local_docker,
                                                monkeypatch):
    rt_obj, relay = runtime
    pool = _cc_pool()
    name = pool.acquire(relay_runtime=rt_obj)
    launched = {}

    def fake_launch(backend, exec_args, **kw):
        launched.update(backend=backend, args=exec_args, kw=kw)
        return "PROC"

    monkeypatch.setattr(rs, "launch", fake_launch)
    proc = pool.exec_claude(
        name, "/cc_sessions/u/c/a",
        ["-p", "--mcp-config", '{"url": "wss://172.17.0.1:19990/ws/tools/x"}'],
        extra_env={"ANTHROPIC_BASE_URL": "https://172.17.0.1:19990/llm",
                   "ANTHROPIC_API_KEY": "sk-1"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc == "PROC" and launched["backend"] is rt_obj.backend
    joined = " ".join(launched["args"])
    assert "ANTHROPIC_BASE_URL=https://pawflow-runtime:19995/llm" in joined
    assert "wss://pawflow-runtime:19995/ws/tools/x" in joined
    assert "172.17.0.1:19990" not in joined
    assert launched["kw"] == {"stdin": subprocess.PIPE,
                              "stdout": subprocess.PIPE, "text": True}


def test_cc_hard_kill_goes_to_the_relay(runtime, no_local_docker):
    rt_obj, relay = runtime
    pool = _cc_pool()
    name = pool.acquire(relay_runtime=rt_obj)
    from core.llm_providers.claude_code import LLMClaudeCodeMixin
    proc = SimpleNamespace(kill=lambda: None, _pf_container=name, _pf_pid=42)
    LLMClaudeCodeMixin._kill_cc_hard(SimpleNamespace(), proc)
    assert any(a[1:] == ["exec", name, "kill", "-9", "-42"]
               for a, _e in relay.execs)


def test_cc_provider_uses_the_relay_and_rewrites_mcp_json(
        runtime, monkeypatch, tmp_path):
    rt_obj, _relay = runtime
    rt_obj.prepare()  # what pool.acquire does when it spawns on the relay
    from core.claude_code_pool import ClaudeCodePool
    from core.llm_providers import claude_code as cc_mod
    workdir = tmp_path / "u" / "c" / "a"
    workdir.mkdir(parents=True)
    (workdir / ".mcp.json").write_text(
        '{"url": "wss://172.17.0.1:19990/ws/tools/x"}', encoding="utf-8")
    calls = {}
    pool = SimpleNamespace(
        acquire=lambda **kw: calls.setdefault("acquire", kw) and "pf-cc-pool-1",
        exec_claude=lambda *a, **kw: calls.setdefault("exec", (a, kw)) and "PROC")
    monkeypatch.setattr(ClaudeCodePool, "instance", classmethod(lambda cls: pool))
    monkeypatch.setattr(cc_mod, "_get_sessions_base", lambda: str(tmp_path))
    monkeypatch.setattr(
        "core.cli_workspace_mounts.build_cli_workspace_mount_args",
        lambda *a, **k: pytest.fail("no workspace mount on a relay"))
    import core.cli_runtime.pool_relay as pr
    monkeypatch.setattr(pr, "relay_runtime_for", lambda client, **kw: rt_obj)
    client = SimpleNamespace(_claude_code_env=lambda workdir: {})
    monkeypatch.setattr("core.cli_process_config.merge_cli_environment",
                        lambda client, managed, u, c: managed)
    monkeypatch.setattr("core.llm_egress.client_proxy_env", lambda *a, **k: {})
    proc, container = cc_mod.LLMClaudeCodeMixin._pool_popen(
        client, str(workdir), ["claude", "-p"], user_id="u",
        conversation_id="c", agent_name="a")
    assert (proc, container) == ("PROC", "pf-cc-pool-1")
    assert calls["acquire"] == {"relay_runtime": rt_obj}
    assert "pawflow-runtime:19995" in (workdir / ".mcp.json").read_text()
