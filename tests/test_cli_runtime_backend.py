"""core.cli_runtime: relay Docker policy and backends."""

import subprocess

import pytest

from core.cli_runtime import (
    LocalDockerBackend,
    RelayDockerBackend,
    RelayRuntimeUnavailable,
    RuntimePolicyError,
    validate_docker_args,
)
from core.cli_runtime.docker_backend import env_names, pick_env

ROOTS = ("/srv/pawflow-sessions", "/home/u/project")
LABELS = ["--label", "org.pawflow.spawned=1",
          "--label", "org.pawflow.server-id=srv1"]
PS = ["ps", "-a", "--filter", "label=org.pawflow.spawned=1",
      "--format", "{{.Names}}"]


def _run(*extra, image="pawflow-claude-code:latest"):
    return ["run", "-d", "--rm", "--name", "pf-x", "--init", *LABELS,
            *extra, image, "infinity"]


def _check(args):
    return validate_docker_args(args, server_id="srv1", mount_roots=ROOTS)


def test_cci_style_run_is_allowed():
    args = _run("-v", "/srv/pawflow-sessions:/cc_sessions_host:rslave",
                "-v", "/home/u/project/sub:/workspace:rw",
                "--add-host", "host.docker.internal:host-gateway",
                "--cap-add", "SYS_ADMIN", "--device", "/dev/fuse",
                "--shm-size", "512m", "--tmpfs", "/tmp:rw,nosuid,size=512m",
                "--user", "root", "--entrypoint", "/usr/bin/sleep",
                "-e", "PAWFLOW_MCP_API_KEY")
    assert _check(args) == args


@pytest.mark.parametrize("extra,needle", [
    (("--privileged",), "--privileged"),
    (("--pid", "host"), "--pid"),
    (("--network", "host"), "network"),
    (("--network=container:abc",), "network"),
    (("--cap-add", "NET_ADMIN"), "capability"),
    (("--device", "/dev/sda"), "device"),
    (("-v", "/var/run/docker.sock:/var/run/docker.sock"), "Docker socket"),
    (("-v", "/srv/pawflow-sessions/../etc:/x"), "escapes"),
    (("-v", "/etc:/x"), "outside"),
    (("-v", "myvol:/x"), "named volumes"),
    (("--mount", "type=bind,src=/,dst=/h"), "--mount"),
    (("-e", "API_TOKEN=abc"), "by name"),
    (("--weird-flag",), "not allowed"),
])
def test_dangerous_run_flags_are_refused(extra, needle):
    with pytest.raises(RuntimePolicyError, match=needle):
        _check(_run(*extra))


def test_windows_host_paths_are_handled():
    roots = ("C:\\Users\\Q\\PawFlow\\runtime", "D:/PawFlow/Ultima7")
    ok = ["run", *LABELS,
          "-v", "c:\\users\\q\\pawflow\\runtime\\stage:/opt/stage:ro",
          "-v", "D:/PawFlow/Ultima7/game:/workspace:rw",
          "pawflow-claude-code:latest"]
    assert validate_docker_args(ok, server_id="srv1", mount_roots=roots) == ok
    for bad in ("E:/other:/x", "D:/PawFlow/Ultima7/../secret:/x",
                "\\\\.\\pipe\\docker_engine:/var/run/docker.sock"):
        with pytest.raises(RuntimePolicyError):
            validate_docker_args(["run", *LABELS, "-v", bad,
                                  "pawflow-claude-code:latest"],
                                 server_id="srv1", mount_roots=roots)
    assert validate_docker_args(
        ["cp", "C:\\stage\\a.py", "pf-x:/opt/a.py"], server_id="srv1")
    backend = RelayDockerBackend(FakeRelay(), relay_id="win", server_id="srv1",
                                 mount_roots=roots)
    backend.write_file("C:/Users/Q/PawFlow/runtime/stage/a.py", b"x")


def test_run_requires_labels_and_an_allowed_image():
    with pytest.raises(RuntimePolicyError, match="image"):
        _check(_run(image="ubuntu:24.04"))
    with pytest.raises(RuntimePolicyError, match="server's label"):
        validate_docker_args(
            ["run", "--label", "org.pawflow.spawned=1",
             "pawflow-claude-code:latest"], server_id="srv1")
    with pytest.raises(RuntimePolicyError, match="spawned label"):
        validate_docker_args(
            ["run", "--label", "org.pawflow.server-id=srv1",
             "pawflow-claude-code:latest"], server_id="srv1")


@pytest.mark.parametrize("args", [
    ["system", "prune"], ["image", "rm", "x"], ["build", "."], [],
    ["exec", "--privileged", "pf-x", "sh"], ["cp", "relative", "pf-x:/a"],
    ["ps"], ["ps", "-a", "--filter", "label=other=1"],
])
def test_other_verbs_are_refused(args):
    with pytest.raises(RuntimePolicyError):
        _check(args)


def test_container_verbs_are_allowed():
    for args in (["exec", "--user", "1000:1000", "pf-x", "tmux", "ls"],
                 ["inspect", "-f", "{{.State.Running}}", "pf-x"],
                 ["rm", "-f", "pf-x"], ["image", "inspect", "img"],
                 ["cp", "/srv/pawflow-sessions/a", "pf-x:/opt/a"], PS,
                 ["ps", "--filter=label=org.pawflow.spawned=1"]):
        assert _check(args) == args


class FakeRelay:
    def __init__(self, connected=True, result=None):
        self.connected = connected
        self.calls = []
        self.result = result or {"stdout": "true\n", "stderr": "",
                                 "returncode": 0}

    def is_connected(self):
        return self.connected

    def cli_runtime(self, argv, *, server_id, timeout=None, env=None):
        self.calls.append((argv, server_id, timeout, env))
        return self.result

    def write_file(self, path, content, local=False):
        self.calls.append(("write", path, content, local))


def _backend(relay):
    return RelayDockerBackend(relay, relay_id="vps1", server_id="srv1",
                              mount_roots=ROOTS)


def test_relay_backend_runs_docker_on_the_host():
    relay = FakeRelay()
    result = _backend(relay).run(
        ["inspect", "-f", "{{.State.Running}}", "pf-x"], timeout=5,
        env={"A": "1"})
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == 0 and result.stdout == "true\n"
    assert relay.calls == [(["inspect", "-f", "{{.State.Running}}", "pf-x"],
                            "srv1", 5, {"A": "1"})]


def test_relay_backend_validates_before_sending():
    relay = FakeRelay()
    with pytest.raises(RuntimePolicyError):
        _backend(relay).run(["run", "--privileged", "x"])
    assert relay.calls == []


def test_disconnected_relay_never_falls_back():
    with pytest.raises(RelayRuntimeUnavailable, match="not connected"):
        _backend(FakeRelay(connected=False)).run(PS)


def test_relay_error_without_returncode_is_unavailable():
    relay = FakeRelay(result={"ok": False, "error": "local=True refused"})
    with pytest.raises(RelayRuntimeUnavailable, match="refused"):
        _backend(relay).run(PS)


def test_relay_stdin_is_refused_and_staging_is_confined():
    backend = _backend(FakeRelay())
    with pytest.raises(ValueError):
        backend.run(PS, input="x")
    with pytest.raises(PermissionError):
        backend.write_file("/etc/passwd", b"x")
    backend.write_file("/srv/pawflow-sessions/stage/a.py", b"x")


def test_local_backend_is_the_current_subprocess_call(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import core.docker_utils as du
    monkeypatch.setattr(du, "docker_cmd", lambda: ["docker"])
    monkeypatch.setattr(subprocess, "run", fake_run)
    LocalDockerBackend().run(["ps"], timeout=7)
    assert seen["cmd"] == ["docker", "ps"] and seen["timeout"] == 7
    assert seen["env"] is None


def test_env_helpers():
    args = ["exec", "-e", "KEY", "-e", "A=1", "pf-x", "cmd"]
    assert env_names(args) == ["KEY"]
    assert pick_env({"KEY": "v", "OTHER": "w"}, ["KEY", "MISSING"]) == {"KEY": "v"}
