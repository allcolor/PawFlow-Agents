"""Dial-back process streams of relay-hosted CLI containers."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import core.cli_runtime.relay_stdio as rs
from core.cli_runtime import registry
from pawflow_relay._relay_ws_proto import encode_masked_frame, read_ws_frame
from pawflow_relay.cli_runtime_policy import split_env_values, split_exec_args
from pawflow_relay.stdio_dialback import bridge_command
from services import runtime_stdio_endpoint as endpoint


@pytest.fixture(autouse=True)
def no_route(monkeypatch):
    monkeypatch.setattr(endpoint, "ensure_runtime_stdio_route", lambda: None)
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


def _serve_endpoint(sock, stream_id):
    from services.filesystem_service import _attach_sync_sock_to_loop

    def _run():
        loop = asyncio.new_event_loop()
        try:
            reader, writer = _attach_sync_sock_to_loop(sock, loop)
            loop.run_until_complete(endpoint.serve(reader, writer, stream_id))
        finally:
            loop.close()
            sock.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread


class DialbackBackend:
    """Fake relay backend: `docker exec -d ... dialback` runs the real bridge."""

    def __init__(self, token_override=None):
        self.calls = []
        self.runtime = SimpleNamespace(
            stdio_url=lambda sid: f"wss://pawflow-runtime:1/ws/runtime-stdio/{sid}")
        self.token_override = token_override
        self.children = []

    def run(self, argv, *, timeout=30, input=None, env=None, text=True):
        self.calls.append((argv, env))
        url = argv[argv.index("--url") + 1]
        command = argv[argv.index("--") + 1:]
        stream_id = url.rsplit("/", 1)[1]
        server, client = socket.socketpair()
        _serve_endpoint(server, stream_id)
        token = self.token_override or env["PAWFLOW_STDIO_TOKEN"]
        client.sendall(encode_masked_frame(0x01, json.dumps(
            {"type": "register", "token": token}).encode()))
        if self.token_override:
            self.reply = json.loads(read_ws_frame(client).payload)
            client.close()
        else:
            threading.Thread(target=bridge_command, args=(client, command),
                             daemon=True).start()
        return subprocess.CompletedProcess(argv, 0, "", "")


PY = sys.executable


def _exec_args(*command):
    return ["--user", "root", "-i", "-e", "SECRET_KEY=v", "pf-x", *command]


def test_streams_and_exit_code_round_trip():
    backend = DialbackBackend()
    proc = rs.launch(backend, _exec_args(
        PY, "-c", "import sys; d=sys.stdin.read(); sys.stdout.write(d.upper());"
        " sys.stderr.write('err'); sys.exit(3)"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    proc.stdin.write("hello\nworld\n")
    proc.stdin.close()
    assert proc.stdout.read() == "HELLO\nWORLD\n"
    assert proc.stderr.read() == "err"
    assert proc.wait(timeout=10) == 3 and proc.poll() == 3
    argv, env = backend.calls[0]
    assert argv[:2] == ["exec", "-d"] and "-i" not in argv
    assert env["PAWFLOW_STDIO_TOKEN"] and env["PAWFLOW_STDIO_TOKEN"] not in argv
    assert argv[argv.index("pf-x") + 1:argv.index("--url")] == ["python3", rs.DIALBACK]


def test_line_by_line_conversation_and_stderr_merge():
    proc = rs.launch(DialbackBackend(), _exec_args(
        PY, "-u", "-c", "import sys\nfor line in sys.stdin:\n"
        "    print('got', line.strip(), flush=True)\n"
        "    print('log', file=sys.stderr, flush=True)"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, bufsize=1)
    proc.stdin.write("a\n")
    proc.stdin.flush()
    lines = {proc.stdout.readline(), proc.stdout.readline()}
    assert lines == {"got a\n", "log\n"}
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0


def test_kill_reports_at_once_and_kills_the_command(tmp_path):
    pidfile = tmp_path / "pid"
    proc = rs.launch(DialbackBackend(), _exec_args(
        PY, "-c", f"import os,time; open({str(pidfile)!r},'w').write(str(os.getpid()));"
        " time.sleep(60)"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    child = int(pidfile.read_text())
    proc.kill()
    assert proc.poll() == -signal.SIGKILL
    assert proc.stdout.read() == b""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("command still running after kill()")


def test_wrong_secret_is_refused_and_launch_times_out(monkeypatch):
    monkeypatch.setattr(rs, "CONNECT_TIMEOUT", 0.5)
    backend = DialbackBackend(token_override="forged")
    from core.cli_runtime import RelayRuntimeUnavailable
    with pytest.raises(RelayRuntimeUnavailable, match="connect back"):
        rs.launch(backend, _exec_args("true"), stdout=subprocess.PIPE)
    assert backend.reply == {"type": "error", "error": "invalid stream token"}
    assert rs._pending == {}


def test_lost_stream_reports_255():
    proc = rs.RelayStdioProcess(["docker"], stdout=subprocess.PIPE)
    server, client = socket.socketpair()
    rs._register("s1", "sec", proc)
    thread = _serve_endpoint(server, "s1")
    client.sendall(encode_masked_frame(0x01, json.dumps(
        {"type": "register", "token": "sec"}).encode()))
    client.sendall(encode_masked_frame(0x02, b"\x01partial"))
    client.close()
    assert proc.wait(timeout=10) == 255
    assert proc.stdout.read() == b"partial"
    thread.join(5)


def test_popen_routing():
    local = []
    registry.docker_popen(["exec", "pf-a", "ls"], lambda a, **k: local.append(a))
    assert local == [["exec", "pf-a", "ls"]]
    registry.bind("pf-r", DialbackBackend())
    with pytest.raises(ValueError):
        registry.docker_popen(["run", "--name", "pf-r", "img"], lambda a, **k: None)
    with pytest.raises(ValueError):
        rs.RelayStdioProcess(["x"], stdin=open(os.devnull))


def test_split_env_values_only_touches_options():
    argv, env = split_env_values(
        ["exec", "-e", "A=1", "--env=B=2", "-e", "C", "-w", "/x", "pf-x",
         "bash", "-e", "D=3"])
    assert argv == ["exec", "-e", "A", "-e", "B", "-e", "C", "-w", "/x", "pf-x",
                    "bash", "-e", "D=3"]
    assert env == {"A": "1", "B": "2"}
    argv, env = split_env_values(["run", "--name", "n", "-e", "K=v=w", "img", "-e", "X=1"])
    assert argv == ["run", "--name", "n", "-e", "K", "img", "-e", "X=1"]
    assert env == {"K": "v=w"}
    assert split_env_values(["ps", "-e", "A=1"]) == (["ps", "-e", "A=1"], {})
    assert split_exec_args(["-u", "1:1", "-i", "pf-x", "sh", "-c", "x"]) == (
        ["-u", "1:1", "-i"], "pf-x", ["sh", "-c", "x"])


def test_relay_backend_never_sends_env_values_in_argv():
    from core.cli_runtime import RelayDockerBackend
    calls = []
    relay = SimpleNamespace(
        is_connected=lambda: True,
        cli_runtime=lambda argv, **kw: calls.append((argv, kw)) or {
            "stdout": "", "stderr": "", "returncode": 0})
    backend = RelayDockerBackend(relay, relay_id="r", server_id="srv1",
                                 mount_roots=())
    backend.run(["exec", "-e", "ANTHROPIC_API_KEY=sk-1", "pf-x", "true"])
    argv, kw = calls[0]
    assert "sk-1" not in " ".join(argv)
    assert kw["env"] == {"ANTHROPIC_API_KEY": "sk-1"}
