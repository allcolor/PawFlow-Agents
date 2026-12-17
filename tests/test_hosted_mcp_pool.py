"""HostedMcpPool: start/stop/status/resume with Docker and stores faked."""

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

import core.hosted_mcp_pool as hp
from core.hosted_mcp_pool import HostedMcpError, HostedMcpPool


class FakeMcpStore:
    def __init__(self):
        self.servers = {}
        self.keys = []
        self.reg = {}
        self.released = []
        self.next_key = 0

    def get_for_conversation(self, conversation_id, agent_name=""):
        for server in self.servers.values():
            if (server["conversation_id"] == conversation_id
                    and server["agent_name"] == agent_name):
                return dict(server)
        return None

    def configure(self, owner, conversation_id, agent_name, label="",
                  enabled=True, **_kw):
        server = {"server_id": "srv_1", "owner_user_id": owner,
                  "conversation_id": conversation_id,
                  "agent_name": agent_name, "enabled": enabled}
        self.servers["srv_1"] = server
        return dict(server)

    def get(self, server_id):
        server = self.servers.get(server_id)
        return dict(server) if server else None

    def set_enabled(self, server_id, enabled):
        self.servers[server_id]["enabled"] = enabled
        return True

    def list_keys(self, server_id):
        return [dict(k) for k in self.keys
                if k["server_id"] == server_id and not k["revoked"]]

    def create_key(self, server_id, label=""):
        self.next_key += 1
        key = {"key_id": f"key_{self.next_key}", "server_id": server_id,
               "label": label, "revoked": False}
        self.keys.append(key)
        return f"raw-secret-{self.next_key}", dict(key)

    def revoke_key(self, server_id, key_id):
        for key in self.keys:
            if key["key_id"] == key_id:
                key["revoked"] = True
        return True

    def get_terminal_registration(self, server_id):
        return dict(self.reg)

    def release_client(self, server_id, client_id):
        self.released.append((server_id, client_id))
        self.reg = {}
        return True


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.fail = {}

    def __call__(self, args, *, timeout=30, env=None):
        self.calls.append((list(args), env))
        verb = args[0]
        code = 0
        stdout = ""
        if verb == "inspect":
            stdout = "true"
        for needle, rc in self.fail.items():
            if needle in args:
                code = rc
        return subprocess.CompletedProcess(args, code, stdout, "boom")

    def find(self, needle):
        return [(a, e) for a, e in self.calls if needle in a]


@pytest.fixture
def env(monkeypatch, tmp_path):
    store = FakeMcpStore()
    docker = FakeDocker()
    agent_updates = []
    monkeypatch.setattr(hp._paths, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(hp._paths, "CLAUDE_SESSIONS_DIR", tmp_path / "cc")
    monkeypatch.setattr(HostedMcpPool, "_docker", staticmethod(docker))
    monkeypatch.setattr(hp, "bridge_base_url", lambda: "https://10.0.0.5:8443")
    from core.mcp_server_store import MCPServerStore
    monkeypatch.setattr(MCPServerStore, "instance",
                        classmethod(lambda cls: store))
    import services.mcp_server_endpoint as endpoint
    monkeypatch.setattr(endpoint, "ensure_mcp_routes", lambda: None)
    monkeypatch.setattr(endpoint, "remove_mcp_relay", lambda server: None)
    import core.conv_agent_config as cac
    monkeypatch.setattr(cac, "get_agent_config",
                        lambda conv, agent: {"llm_service": "svc-agy"})
    monkeypatch.setattr(cac, "set_agent_config",
                        lambda conv, agent, cfg: agent_updates.append(cfg))
    config = {"provider": "hosted_agy", "default_model": "m1",
              "cli_environment": "FOO=bar", "hosted_allow_exec": True,
              "docker_cpu_limit": "2", "docker_memory_limit": ""}
    from core.service_registry import ServiceRegistry
    registry = SimpleNamespace(
        resolve_definition=lambda sid, user_id="", conv_id="": (
            SimpleNamespace(config=config) if sid == "svc-agy" else None))
    monkeypatch.setattr(ServiceRegistry, "get_instance",
                        classmethod(lambda cls: registry))
    from core.conversation_store import ConversationStore
    monkeypatch.setattr(
        ConversationStore, "instance",
        classmethod(lambda cls: SimpleNamespace(
            resolve_owner=lambda conv: "alice")))
    import core.cli_workspace_mounts as cwm
    monkeypatch.setattr(
        cwm, "build_cli_workspace_mount_args",
        lambda conv, agent, user_id="": ["-v", "/srv/ws:/workspace"])
    import core.docker_utils as du
    monkeypatch.setattr(du, "get_server_id", lambda: "server123456789")
    monkeypatch.setattr(du, "to_host_path", lambda p: p)
    monkeypatch.setattr(du, "translate_path", lambda p: p)
    monkeypatch.setattr(du, "get_host_ip", lambda: "10.0.0.5")
    import core.llm_egress as egress
    monkeypatch.setattr(egress, "settings_for_service",
                        lambda sid, user_id="", conversation_id="": None)
    pool = HostedMcpPool()
    return SimpleNamespace(pool=pool, store=store, docker=docker,
                           config=config, tmp=tmp_path,
                           agent_updates=agent_updates)


def test_start_installs_one_client_and_launches_detached_tmux(env):
    old = env.store.create_key("srv_1", label="hosted")[1]
    other = env.store.create_key("srv_1", label="CLI key")[1]
    session = env.pool.start("alice", "conv-1", "worker")

    assert session.client == "agy" and session.server_id == "srv_1"
    assert {"runtime_kind": "external_mcp"} in env.agent_updates
    keys = {k["key_id"]: k["revoked"] for k in env.store.keys}
    assert keys[old["key_id"]] is True
    assert keys[other["key_id"]] is False
    assert keys[session.key_id] is False

    run_args, _ = env.docker.find("run")[0]
    assert "org.pawflow.kind=hosted-mcp" in run_args
    assert "/srv/ws:/workspace" in run_args
    assert "--cpus" in run_args and "--memory" not in run_args
    assert run_args[-2:] == ["pawflow-claude-code:latest", "infinity"]

    install_args, install_env = env.docker.find("--non-interactive")[0]
    assert "raw-secret-3" not in " ".join(install_args)
    assert install_env["PAWFLOW_MCP_API_KEY"] == "raw-secret-3"
    assert install_args[install_args.index("--clients") + 1] == "agy"
    assert install_args[install_args.index("--relay-dir") + 1] == "/workspace"
    assert install_args[install_args.index("--url") + 1] == (
        "https://10.0.0.5:8443/mcp/srv_1")
    assert "--allow-exec" in install_args and "--readonly" not in install_args

    launch_args, launch_env = env.docker.find("--detach")[0]
    assert launch_args[launch_args.index("--tmux-session") + 1] == "pawflow"
    assert launch_args[launch_args.index("--client") + 1] == "agy"
    # agy takes no model argument
    assert "m1" not in launch_args
    assert launch_env["FOO"] == "bar"
    assert launch_env["PAWFLOW_RELAY_INSECURE"] == "1"
    assert launch_env["HOME"] == "/pawflow-hosted/home"
    assert "-e" in launch_args and "FOO" in launch_args

    running = json.loads(
        (env.tmp / "sessions" / "hosted-mcp" / "running.json").read_text())
    assert running == [["alice", "conv-1", "worker"]]
    bundle = env.tmp / "cc" / "alice" / "conv-1" / "worker" / ".hosted-mcp" / "bundle"
    assert (bundle / "install.py").is_file()
    assert (bundle / "runtime" / "pawflow_relay" / "mcp_stdio.py").is_file()


def test_start_passes_model_to_clients_that_take_one(env):
    env.config["provider"] = "hosted_cc"
    env.pool.start("alice", "conv-1", "worker")
    launch_args, _ = env.docker.find("--detach")[0]
    assert launch_args[-3:] == ["--", "--model", "m1"]


def test_start_without_mounted_workspace_uses_isolated_workdir(env, monkeypatch):
    import core.cli_workspace_mounts as cwm
    monkeypatch.setattr(cwm, "build_cli_workspace_mount_args",
                        lambda conv, agent, user_id="": [])
    env.pool.start("alice", "conv-1", "worker")
    install_args, _ = env.docker.find("--non-interactive")[0]
    assert install_args[install_args.index("--relay-dir") + 1] == (
        "/pawflow-hosted/workdir")


def test_egress_keeps_pawflow_host_direct(env, monkeypatch):
    import core.llm_egress as egress
    monkeypatch.setattr(egress, "settings_for_service",
                        lambda sid, user_id="", conversation_id="": object())
    monkeypatch.setattr(egress, "proxy_url",
                        lambda *a, **k: "http://pawflow:t@10.0.0.5:8443")
    env.pool.start("alice", "conv-1", "worker")
    _args, launch_env = env.docker.find("--detach")[0]
    assert launch_env["HTTPS_PROXY"] == "http://pawflow:t@10.0.0.5:8443"
    assert "10.0.0.5" in launch_env["NO_PROXY"].split(",")


def test_local_client_lease_blocks_start(env):
    env.store.configure("alice", "conv-1", "worker")
    env.store.reg = {"active_client_id": "local", "terminal_kind": "tmux",
                     "terminal_target": "pawflow-mcp-cc-abc:0.0",
                     "client_heartbeat_at": time.time()}
    with pytest.raises(HostedMcpError, match="another MCP client"):
        env.pool.start("alice", "conv-1", "worker")
    assert not env.docker.find("run")
    assert env.pool.status("alice", "conv-1", "worker")["state"] == "error"


def test_failed_install_revokes_key_and_removes_container(env):
    env.docker.fail = {"--non-interactive": 1}
    with pytest.raises(HostedMcpError, match="installer failed"):
        env.pool.start("alice", "conv-1", "worker")
    assert all(k["revoked"] for k in env.store.keys)
    assert env.docker.find("rm")
    status = env.pool.status("alice", "conv-1", "worker")
    assert status["state"] == "error" and "installer failed" in status["error"]


def test_status_ready_once_bridge_registers_hosted_terminal(env):
    env.pool.start("alice", "conv-1", "worker")
    assert env.pool.status("alice", "conv-1", "worker")["state"] == "running"
    env.store.reg = {"active_client_id": "c1", "terminal_kind": "tmux",
                     "terminal_target": "pawflow:0.0",
                     "client_heartbeat_at": time.time()}
    assert env.pool.status("alice", "conv-1", "worker")["state"] == "ready"
    assert env.pool.find_session("alice", "conv-1", "worker") is not None
    assert env.pool.find_session(
        "alice", "conv-1", "worker", service_id="other") is None
    rows = env.pool.list_sessions("alice", "conv-1")
    assert rows[0]["provider"] == "hosted_agy"


def test_stop_releases_hosted_lease_revokes_key_and_forgets(env):
    session = env.pool.start("alice", "conv-1", "worker")
    env.store.reg = {"active_client_id": "c1", "terminal_kind": "tmux",
                     "terminal_target": "pawflow:0.0",
                     "client_heartbeat_at": time.time()}
    assert env.pool.stop("alice", "conv-1", "worker") is True
    assert env.store.released == [("srv_1", "c1")]
    assert [k for k in env.store.keys if k["key_id"] == session.key_id][0]["revoked"]
    assert ["rm", "-f", session.name] in [a for a, _ in env.docker.calls]
    assert env.pool.status("alice", "conv-1", "worker") == {"state": "stopped"}
    assert env.pool._read_running() == []
    assert env.pool.stop("alice", "conv-1", "worker") is False


def test_stop_never_releases_a_local_client_lease(env):
    env.pool.start("alice", "conv-1", "worker")
    env.store.reg = {"active_client_id": "local", "terminal_kind": "tmux",
                     "terminal_target": "pawflow-mcp-cc-abc:0.0"}
    env.pool.stop("alice", "conv-1", "worker")
    assert env.store.released == []


def test_resume_all_restarts_remembered_agents(env, monkeypatch):
    env.pool._remember_running(("alice", "conv-1", "worker"), True)
    started = []
    monkeypatch.setattr(env.pool, "start_async",
                        lambda *key: started.append(key))
    assert env.pool.resume_all() == 1
    assert started == [("alice", "conv-1", "worker")]


def test_non_hosted_service_is_refused(env):
    env.config["provider"] = "openai"
    with pytest.raises(HostedMcpError, match="not a hosted MCP service"):
        env.pool.start("alice", "conv-1", "worker")


class FakeRelayRuntime:
    relay_id = "vps1"

    def __init__(self):
        self.backend = object()
        self.calls = []

    def prepare(self):
        self.calls.append("prepare")

    def run_args(self):
        return ["--add-host", "pawflow-runtime:172.18.0.5", "--device", "/dev/fuse"]

    def runtime_url(self, url):
        return str(url).replace("10.0.0.5:8443", "pawflow-runtime:19995")

    def copy_in(self, name, files, packages=()):
        self.calls.append(("copy_in", [dest for _src, dest in packages]))

    def start_session_view(self, name, user_slot):
        self.calls.append(("view", user_slot))

    def release(self):
        self.calls.append("release")


def test_start_on_an_execution_relay(env, monkeypatch):
    import core.cli_runtime.relay_runtime as rr
    from core.cli_runtime import registry
    fake = FakeRelayRuntime()
    monkeypatch.setattr(rr, "resolve_relay_runtime", lambda *a, **k: fake)
    registry._reset_for_tests()
    try:
        session = env.pool.start("alice", "conv-1", "worker")
        assert registry.backend_for(session.name) is fake.backend
    finally:
        registry._reset_for_tests()
    run_args, _ = env.docker.find("run")[0]
    assert "-v" not in run_args and "/dev/fuse" in run_args
    assert fake.calls[:3] == ["prepare",
                              ("copy_in", ["/opt/pawflow/pawflow_relay"]),
                              ("view", "/cc_sessions_host/alice")]
    link, _ = env.docker.find("ln")[0]
    assert link[-2:] == ["/cc_sessions_host/alice/conv-1/worker/.hosted-mcp",
                         "/pawflow-hosted"]
    install_args, _ = env.docker.find("--non-interactive")[0]
    assert install_args[install_args.index("--url") + 1] == (
        "https://pawflow-runtime:19995/mcp/srv_1")
    assert install_args[install_args.index("--relay-dir") + 1] == (
        "/pawflow-hosted/workdir")
    assert not env.docker.find("chown")


def _load_launcher():
    import importlib.util
    from pathlib import Path
    path = Path(hp.__file__).resolve().parents[1] / "scripts" / "mcp-session-launcher.py"
    spec = importlib.util.spec_from_file_location("_launcher_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_session_launcher_detach_pins_grid_and_never_attaches(monkeypatch, tmp_path):
    launcher = _load_launcher()
    calls = []
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "/usr/bin/tmux")

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1 if "has-session" in args else 0)

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    monkeypatch.setattr(launcher.subprocess, "call",
                        lambda *a, **k: pytest.fail("must not attach"))
    rc = launcher._run_tmux(
        tmp_path / "session.json", "agy", ["agy"], {}, str(tmp_path),
        tmp_path / "marker.jsonl", session_name="pawflow", detach=True)
    assert rc == 0
    created = [c for c in calls if "new-session" in c][0]
    assert created[created.index("-s") + 1] == "pawflow"
    assert created[created.index("-x") + 1] == "220"
    assert "PAWFLOW_MCP_TERMINAL_TARGET=pawflow:0.0" in created[-1]
    assert any("window-size" in c for c in calls)


def test_session_launcher_rejects_unsafe_session_name(tmp_path, monkeypatch):
    launcher = _load_launcher()
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "/usr/bin/tmux")
    with pytest.raises(ValueError):
        launcher._run_tmux(
            tmp_path / "s.json", "cc", ["claude"], {}, str(tmp_path),
            tmp_path / "m", session_name="bad;name", detach=True)
