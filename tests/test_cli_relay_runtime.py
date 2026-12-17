"""Relay-hosted CLI containers: RelayRuntime and the CCI spawn path."""

import base64
import io
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

import core.cli_runtime.relay_runtime as rr
from core.cli_runtime import RelayRuntimeUnavailable, registry


@pytest.fixture(autouse=True)
def env(monkeypatch):
    import core.llm_egress as egress
    import core.docker_utils as du
    monkeypatch.setattr(egress, "_listener_port", lambda: 19990)
    monkeypatch.setattr(du, "get_host_ip", lambda: "172.17.0.1")
    monkeypatch.setattr(du, "get_server_id", lambda: "srv1")
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


def test_rewrite_only_pawflow_internal_urls():
    text = ("wss://172.17.0.1:19990/ws/tools/abc "
            "http://pawflow:tok@172.17.0.1:19990 "
            "https://host.docker.internal:19990/x "
            "https://api.anthropic.com/v1 http://172.17.0.1:8080/other")
    out = rr.rewrite_pawflow_urls(text, "pawflow-runtime:19995")
    assert "wss://pawflow-runtime:19995/ws/tools/abc" in out
    assert "http://pawflow:tok@pawflow-runtime:19995" in out
    assert "https://pawflow-runtime:19995/x" in out
    assert "https://api.anthropic.com/v1" in out
    assert "http://172.17.0.1:8080/other" in out


def test_archive_skips_caches(tmp_path):
    pkg = tmp_path / "pawflow_relay"
    (pkg / "__pycache__").mkdir(parents=True)
    (pkg / "a.py").write_text("x")
    (pkg / "__pycache__" / "a.pyc").write_text("x")
    single = tmp_path / "bridge.py"
    single.write_text("y")
    data = rr.build_archive([(single, "/opt/pawflow/bridge.py")],
                            [(pkg, "/opt/pawflow/pawflow_relay")])
    names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
    assert "opt/pawflow/bridge.py" in names
    assert "opt/pawflow/pawflow_relay/a.py" in names
    assert not any("__pycache__" in n for n in names)


def _getter(value):
    return lambda key, default=None: value if key == "cli_execution_relay" else default


def test_no_relay_means_server():
    assert rr.resolve_relay_runtime(_getter(""), user_id="u",
                                    conversation_id="c", agent_name="a") is None


@pytest.mark.parametrize("relay,message", [
    (None, "not connected"),
    (SimpleNamespace(is_connected=lambda: False, _user_id="u"), "not connected"),
    (SimpleNamespace(is_connected=lambda: True, _user_id="other"), "another user"),
])
def test_unusable_relay_fails_without_fallback(monkeypatch, relay, message):
    from core.service_registry import ServiceRegistry
    monkeypatch.setattr(ServiceRegistry, "get_instance", classmethod(
        lambda cls: SimpleNamespace(resolve=lambda *a, **k: relay)))
    with pytest.raises(RelayRuntimeUnavailable, match=message):
        rr.resolve_relay_runtime(_getter("vps1"), user_id="u",
                                 conversation_id="c", agent_name="a")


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
        if argv[1:2] == ["ps"]:
            return {"stdout": "pf-srv1-cci-old\npf-srv1-cci-live\n",
                    "stderr": "", "returncode": 0}
        if argv[1:2] == ["exec"] and "test" in argv:
            return {"stdout": "", "stderr": "",
                    "returncode": 0 if self.ready else 1}
        if "pawflow_relay.runtime_fs_mount" in argv:
            self.ready = True
        return {"stdout": "", "stderr": "", "returncode": 0}


@pytest.fixture
def runtime(monkeypatch):
    from core.service_registry import ServiceRegistry
    relay = FakeRelay()
    registry.bind("pf-srv1-cci-live", object())
    monkeypatch.setattr(ServiceRegistry, "get_instance", classmethod(
        lambda cls: SimpleNamespace(resolve=lambda *a, **k: relay)))
    import services.runtime_fs_endpoint as ep
    monkeypatch.setattr(ep, "ensure_runtime_fs_route", lambda: None)
    import core.cli_runtime.runtime_token as rt
    monkeypatch.setattr(rt, "_signing_key", lambda: b"k" * 32)
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)
    result = rr.resolve_relay_runtime(_getter("vps1"), user_id="u",
                                      conversation_id="c", agent_name="a")
    result.prepare()
    return result, relay


def test_prepare_opens_the_tunnel_and_mints_a_token(runtime):
    rt_obj, relay = runtime
    removed = [a for a, _e in relay.execs if a[1] == "rm"]
    assert removed == [["docker", "rm", "-f", "pf-srv1-cci-old"]]
    assert (rt_obj.tunnel_host, rt_obj.tunnel_port) == ("172.18.0.5", 19995)
    assert rt_obj.token and rt_obj.runtime_id
    assert rt_obj.run_args() == [
        "--add-host", "pawflow-runtime:172.18.0.5", "--device", "/dev/fuse",
        "--security-opt", "apparmor=unconfined"]
    assert rt_obj.fs_url().startswith("wss://pawflow-runtime:19995/ws/runtime-fs/")


def test_copy_in_uses_exec_chunks_only(runtime, tmp_path, monkeypatch):
    rt_obj, relay = runtime
    monkeypatch.setattr(rr, "_COPY_CHUNK", 64)
    source = tmp_path / "f.py"
    source.write_text("print('x')\n" * 50)
    before = len(relay.execs)
    rt_obj.copy_in("pf-x", [(source, "/opt/pawflow/f.py")])
    argvs = [argv for argv, _env in relay.execs[before:]]
    assert all(a[:2] == ["docker", "exec"] for a in argvs)
    chunks = [a[-1] for a in argvs if "base64" in " ".join(a)]
    assert len(chunks) > 1
    data = base64.b64decode("".join(chunks))
    assert "opt/pawflow/f.py" in tarfile.open(fileobj=io.BytesIO(data)).getnames()
    assert "tar -xzf" in argvs[-1][-1]


def test_session_view_passes_the_token_by_name(runtime):
    rt_obj, relay = runtime
    rt_obj.start_session_view("pf-x", "/cc_sessions_host/u")
    mount_argv, mount_env = next((a, e) for a, e in relay.execs
                                 if "pawflow_relay.runtime_fs_mount" in a)
    assert rt_obj.token not in " ".join(mount_argv)
    assert mount_env == {"PAWFLOW_RUNTIME_TOKEN": rt_obj.token}
    assert mount_argv[mount_argv.index("--user-slot") + 1] == "/cc_sessions_host/u"


def test_session_view_timeout_fails(runtime, monkeypatch):
    rt_obj, relay = runtime
    relay.cli_runtime = lambda *a, **k: {"stdout": "", "stderr": "", "returncode": 1}
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(rr.time, "monotonic", lambda: next(clock))
    with pytest.raises(RelayRuntimeUnavailable, match="did not come up"):
        rt_obj.start_session_view("pf-x", "/cc_sessions_host/u")


def test_cci_spawn_on_a_relay(runtime, monkeypatch, tmp_path):
    """No server mount, tunnel host entry, FUSE device, bound name, exec copy."""
    rt_obj, relay = runtime
    from core.claude_code_interactive_pool import InteractiveClaudeCodePool
    import core._cci_pool_spawn as spawn
    monkeypatch.setattr(spawn._paths, "CLAUDE_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(spawn, "translate_path", lambda p: p)
    monkeypatch.setattr(spawn, "to_host_path", lambda p: p)
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: pytest.fail("no local docker call"))
    pool = InteractiveClaudeCodePool.__new__(InteractiveClaudeCodePool)
    pool.run_uid, pool.run_gid = "1000", "1000"
    name = pool._spawn_container(user_id="u", conversation_id="c",
                                 agent_name="a", intercept=False,
                                 relay_runtime=rt_obj)
    run_argv = next(a for a, _e in relay.execs if a[1] == "run")
    assert "-v" not in run_argv
    assert "pawflow-runtime:172.18.0.5" in run_argv
    assert "/dev/fuse" in run_argv
    assert registry.backend_for(name) is rt_obj.backend
    assert any("pawflow_relay.runtime_fs_mount" in a for a, _e in relay.execs)
    assert not any(a[1] == "cp" for a, _e in relay.execs)
