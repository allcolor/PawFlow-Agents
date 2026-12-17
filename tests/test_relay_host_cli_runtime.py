"""Relay host helper `cli_runtime`: the relay re-checks every Docker argv."""

import json
import subprocess

import pytest

from pawflow_relay._host_cli_runtime import run_cli_runtime
from pawflow_relay.cli_runtime_policy import (
    RuntimePolicyError,
    container_name_of,
    target_names,
)

LABELS = ["--label", "org.pawflow.spawned=1",
          "--label", "org.pawflow.server-id=srv1"]


class Docker:
    """Fake `subprocess.run` for docker: containers -> labels."""

    def __init__(self, containers=None):
        self.containers = containers or {}
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if argv[1] == "inspect" and "{{json .Config.Labels}}" in argv:
            name = argv[-1]
            if name not in self.containers:
                return subprocess.CompletedProcess(argv, 1, "", "No such object")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(self.containers[name]) + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    def commands(self):
        return [argv for argv, _kw in self.calls
                if "{{json .Config.Labels}}" not in argv]


OWNED = {"org.pawflow.spawned": "1", "org.pawflow.server-id": "srv1"}


def _req(argv, **kw):
    return {"argv": argv, "server_id": "srv1", **kw}


def test_run_of_a_pawflow_container_is_executed_without_a_shell():
    docker = Docker()
    argv = ["run", "-d", "--name", "pf-srv1-cci-1", *LABELS,
            "--device", "/dev/fuse", "--cap-add", "SYS_ADMIN",
            "pawflow-claude-code:latest", "infinity"]
    result = run_cli_runtime(_req(argv, timeout=20), run=docker)
    assert result == {"stdout": "ok\n", "stderr": "", "returncode": 0}
    (called, kw), = docker.calls
    assert called == ["docker", *argv]
    assert kw["timeout"] == 20 and "shell" not in kw


@pytest.mark.parametrize("argv", [
    ["run", *LABELS, "-v", "/:/host", "pawflow-claude-code:latest"],
    ["run", *LABELS, "--privileged", "pawflow-claude-code:latest"],
    ["run", *LABELS, "ubuntu:24.04"],
    ["run", "--label", "org.pawflow.spawned=1", "--label",
     "org.pawflow.server-id=other", "pawflow-claude-code:latest"],
    ["ps"], ["system", "prune", "-f"], ["exec"],
])
def test_refused_argv_never_reaches_docker(argv):
    docker = Docker()
    with pytest.raises(RuntimePolicyError):
        run_cli_runtime(_req(argv), run=docker)
    assert docker.calls == []


def test_request_shape_is_checked():
    with pytest.raises(RuntimePolicyError):
        run_cli_runtime({"argv": "ps -a", "server_id": "srv1"}, run=Docker())
    with pytest.raises(RuntimePolicyError):
        run_cli_runtime({"argv": ["ps"]}, run=Docker())


@pytest.mark.parametrize("labels", [
    None, {}, {"org.pawflow.spawned": "1"},
    {"org.pawflow.spawned": "1", "org.pawflow.server-id": "other"},
])
def test_commands_on_foreign_containers_are_refused(labels):
    containers = {"pf-x": labels} if labels is not None else {}
    docker = Docker(containers)
    for argv in (["exec", "--user", "root", "pf-x", "sh", "-c", "id"],
                 ["rm", "-f", "pf-x"], ["kill", "--signal=KILL", "pf-x"],
                 ["cp", "/tmp/a", "pf-x:/opt/a"]):
        result = run_cli_runtime(_req(argv), run=docker)
        assert result["returncode"] == 1
    assert docker.commands() == []


def test_every_named_target_must_be_owned():
    docker = Docker({"pf-a": OWNED, "pf-b": {}})
    result = run_cli_runtime(_req(["rm", "-f", "pf-a", "pf-b"]), run=docker)
    assert result["returncode"] == 1 and "pf-b" in result["stderr"]
    assert docker.commands() == []


def test_owned_container_commands_run_with_only_named_env():
    docker = Docker({"pf-x": OWNED})
    argv = ["exec", "-d", "--user", "root", "-e", "PAWFLOW_RUNTIME_TOKEN",
            "pf-x", "python3", "-m", "pawflow_relay.runtime_fs_mount"]
    result = run_cli_runtime(_req(argv, env={
        "PAWFLOW_RUNTIME_TOKEN": "t", "OTHER_SECRET": "s"}), run=docker)
    assert result["returncode"] == 0
    (called, kw), = [(a, k) for a, k in docker.calls
                     if "{{json .Config.Labels}}" not in a]
    assert called == ["docker", *argv]
    assert kw["env"]["PAWFLOW_RUNTIME_TOKEN"] == "t"
    assert "OTHER_SECRET" not in kw["env"]


def test_timeout_is_reported_and_bounded():
    def slow(argv, **kw):
        if "{{json .Config.Labels}}" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(OWNED), "")
        assert kw["timeout"] == 600.0
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    result = run_cli_runtime(_req(["logs", "pf-x"], timeout=99999), run=slow)
    assert result["returncode"] == 124


@pytest.mark.parametrize("argv,names", [
    (["exec", "-e", "A", "--user", "1:1", "pf-x", "ls"], ["pf-x"]),
    (["inspect", "-f", "{{.State.Running}}", "pf-x"], ["pf-x"]),
    (["rm", "-f", "pf-a", "pf-b"], ["pf-a", "pf-b"]),
    (["cp", "/a", "pf-x:/b"], ["pf-x"]),
    (["cp", "C:\\a", "pf-x:/b"], ["pf-x"]),
    (["run", "--name", "pf-n", "img"], []),
])
def test_target_names(argv, names):
    assert target_names(argv) == names
    expected = "pf-n" if argv[0] == "run" else names[-1]
    assert container_name_of(argv) == expected


def _host_helper_call(request, *, allow_exec):
    import socket
    import threading

    from pawflow_relay._thread_host import _RelayHostHelperMixin

    class _Host(_RelayHostHelperMixin):
        def _log(self, message):
            pass

    host = _Host.__new__(_Host)
    host._host_helper_token = "helper-token"
    host.allow_local, host.allow_exec = True, allow_exec
    host.allow_service_tunnels = host.allow_remote_desktop = False
    host.directory = "."
    client, server = socket.socketpair()
    thread = threading.Thread(target=host._handle_host_helper_conn,
                              args=(server,), daemon=True)
    thread.start()
    client.sendall((json.dumps({**request, "_host_helper_token": "helper-token"})
                    + "\n").encode())
    reply = b""
    while not reply.endswith(b"\n"):
        chunk = client.recv(65536)
        if not chunk:
            break
        reply += chunk
    thread.join(5)
    client.close()
    server.close()
    return json.loads(reply)


def test_host_helper_requires_exec_for_cli_runtime(monkeypatch):
    import pawflow_relay._host_cli_runtime as hcr
    monkeypatch.setattr(hcr, "run_cli_runtime",
                        lambda req: pytest.fail("must not run"))
    reply = _host_helper_call({"action": "cli_runtime", "argv": ["ps"]},
                              allow_exec=False)
    assert reply == {"type": "error",
                     "error": "Host action requires allow_local and allow_exec"}


def test_host_helper_runs_and_refuses_through_the_policy(monkeypatch):
    import pawflow_relay._host_cli_runtime as hcr
    monkeypatch.setattr(hcr.subprocess, "run", Docker({"pf-x": OWNED}))
    ok = _host_helper_call({"action": "cli_runtime", "server_id": "srv1",
                            "argv": ["rm", "-f", "pf-x"]}, allow_exec=True)
    assert ok == {"type": "result", "data": {
        "stdout": "ok\n", "stderr": "", "returncode": 0}}
    refused = _host_helper_call({"action": "cli_runtime", "server_id": "srv1",
                                 "argv": ["system", "prune"]}, allow_exec=True)
    assert refused["type"] == "error" and "verb not allowed" in refused["error"]
