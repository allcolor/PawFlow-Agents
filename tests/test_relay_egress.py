"""Relay side of LLM egress tunnels (pawflow_relay._relay_egress)."""

import json
import socket
import threading
import time

import pytest

from pawflow_relay import _relay_egress as egress
from pawflow_relay._relay_dispatch import _DISPATCH
from pawflow_relay._relay_msg_loop import (
    _INTERACTIVE_ACTIONS, _STREAM_CLOSE_ACTIONS, _STREAM_IO_ACTIONS)
from pawflow_relay._relay_state import RelayWorkerState
from pawflow_relay.binary_channel import CHANNEL_EGRESS, decode, encode


def _echo_server():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def _serve():
        conn, _ = srv.accept()
        with conn:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                conn.sendall(b"echo:" + data)

    threading.Thread(target=_serve, daemon=True).start()
    return srv, srv.getsockname()[1]


class _Frames:
    def __init__(self):
        self.frames = []
        self.cond = threading.Condition()

    def __call__(self, frame, opcode=0x01):
        with self.cond:
            self.frames.append((frame, opcode))
            self.cond.notify_all()

    def wait(self, predicate, timeout=5):
        deadline = time.time() + timeout
        with self.cond:
            while not predicate(self.frames):
                left = deadline - time.time()
                assert left > 0, f"timed out; frames={self.frames!r}"
                self.cond.wait(left)


@pytest.mark.parametrize("host,port", [
    ("", 443), ("a b", 443), ("x/y", 443), ("user@host", 443),
    ("example.com", 0), ("example.com", 70000), ("example.com", "nope"),
])
def test_validate_target_rejects_bad_targets(host, port):
    with pytest.raises(ValueError):
        egress.validate_target(host, port)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "192.168.1.10", "172.17.0.2", "169.254.169.254",
    "::1", "0.0.0.0",
])
def test_connect_public_refuses_non_public_resolution(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (family, socket.SOCK_STREAM, 6, "", (address, 443))])
    with pytest.raises(PermissionError):
        egress.connect_public("api.example.com", 443)


def test_public_ip_check():
    assert egress._is_public_ip("1.1.1.1")
    assert egress._is_public_ip("2606:4700::1111")
    assert not egress._is_public_ip("::ffff:127.0.0.1")
    assert not egress._is_public_ip("not-an-ip")


def test_container_egress_requires_allow_exec():
    state = RelayWorkerState()
    result = egress.egress_open(
        state, {"session_id": "s1", "host": "example.com", "port": 443},
        _Frames(), allow_local=True, allow_exec=False)
    assert result["ok"] is False
    assert "allow-exec" in result["error"]
    assert state.egress_sessions == {}


def test_host_egress_requires_allow_local():
    state = RelayWorkerState()
    result = egress.egress_open(
        state, {"session_id": "s1", "host": "example.com", "port": 443,
                "via_host": True},
        _Frames(), allow_local=False, allow_exec=True)
    assert result["ok"] is False
    assert "allow-local" in result["error"]


def test_host_egress_in_docker_without_helper_refuses(monkeypatch):
    monkeypatch.delenv("PAWFLOW_HOST_HELPER", raising=False)
    monkeypatch.setattr(egress, "_running_in_docker", lambda: True)
    monkeypatch.setattr(egress, "connect_public",
                        lambda *a, **k: pytest.fail("must not egress from container"))
    result = egress.egress_open(
        RelayWorkerState(),
        {"session_id": "s1", "host": "example.com", "port": 443, "via_host": True},
        _Frames(), allow_local=True, allow_exec=True)
    assert result["ok"] is False
    assert "host helper" in result["error"]


def test_host_egress_uses_host_helper(monkeypatch):
    calls = []
    a, b = socket.socketpair()
    monkeypatch.setenv("PAWFLOW_HOST_HELPER", "host.docker.internal:4000")
    monkeypatch.setenv("PAWFLOW_HOST_HELPER_TOKEN", "cap")

    def _fake(helper, token, host, port, timeout=15):
        calls.append((helper, token, host, port))
        return a
    monkeypatch.setattr(egress, "open_host_egress_socket", _fake)
    state = RelayWorkerState()
    try:
        result = egress.egress_open(
            state, {"session_id": "s1", "host": "api.example.com", "port": 443,
                    "via_host": True},
            _Frames(), allow_local=True, allow_exec=False)
        assert result == {"ok": True}
        assert calls == [("host.docker.internal:4000", "cap", "api.example.com", 443)]
    finally:
        egress.egress_close(state, {"session_id": "s1"})
        b.close()


def test_tunnel_round_trip_and_close(monkeypatch):
    srv, port = _echo_server()
    monkeypatch.setattr(egress, "_is_public_ip", lambda value: True)
    frames = _Frames()
    state = RelayWorkerState()
    try:
        result = egress.egress_open(
            state, {"session_id": "sess", "host": "127.0.0.1", "port": port},
            frames, allow_local=False, allow_exec=True)
        assert result == {"ok": True}
        assert egress.egress_send(
            state, {"session_id": "sess", "payload": b"hello"}) == {"ok": True}
        frames.wait(lambda fs: any(op == 0x02 for _f, op in fs))
        frame, opcode = next(f for f in frames.frames if f[1] == 0x02)
        channel, _op, sid, payload = decode(frame)
        assert (channel, sid, payload) == (CHANNEL_EGRESS, "sess", b"echo:hello")

        egress.egress_close(state, {"session_id": "sess"})
        frames.wait(lambda fs: any(op == 0x01 for _f, op in fs))
        closes = [json.loads(f) for f, op in frames.frames if op == 0x01]
        assert closes == [{"type": "egress_close", "session_id": "sess"}]
        assert state.egress_sessions == {}
    finally:
        srv.close()


def test_send_to_unknown_session_fails():
    result = egress.egress_send(RelayWorkerState(), {"session_id": "x", "payload": b"a"})
    assert result["ok"] is False


def test_duplicate_session_id_refused(monkeypatch):
    state = RelayWorkerState()
    state.egress_sessions["dup"] = {"sock": None}
    result = egress.egress_open(
        state, {"session_id": "dup", "host": "example.com", "port": 443},
        _Frames(), allow_local=True, allow_exec=True)
    assert result["ok"] is False


def test_open_host_egress_socket_keeps_tunnel_bytes():
    helper = socket.socket()
    helper.bind(("127.0.0.1", 0))
    helper.listen(1)
    seen = {}

    def _serve():
        conn, _ = helper.accept()
        buf = b""
        while b"\n" not in buf:
            buf += conn.recv(4096)
        seen.update(json.loads(buf.split(b"\n")[0]))
        # Result line and the vendor's first bytes in one segment.
        conn.sendall(b'{"type":"result","data":{"ok":true}}\nTLS-BYTES')
        time.sleep(0.2)
        conn.close()

    threading.Thread(target=_serve, daemon=True).start()
    sock = egress.open_host_egress_socket(
        f"127.0.0.1:{helper.getsockname()[1]}", "cap", "api.example.com", 443)
    try:
        assert sock.recv(64) == b"TLS-BYTES"
        assert seen == {"action": "egress_connect", "host": "api.example.com",
                        "port": 443, "_host_helper_token": "cap"}
    finally:
        sock.close()
        helper.close()


def test_open_host_egress_socket_raises_on_rejection():
    helper = socket.socket()
    helper.bind(("127.0.0.1", 0))
    helper.listen(1)

    def _serve():
        conn, _ = helper.accept()
        conn.recv(4096)
        conn.sendall(b'{"type":"error","error":"not public"}\n')
        conn.close()

    threading.Thread(target=_serve, daemon=True).start()
    with pytest.raises(ConnectionError, match="not public"):
        egress.open_host_egress_socket(
            f"127.0.0.1:{helper.getsockname()[1]}", "cap", "10.0.0.1", 443)
    helper.close()


def test_dispatch_and_loop_wiring():
    assert {"egress_open", "egress_send", "egress_close"} <= set(_DISPATCH)
    assert "egress_open" in _INTERACTIVE_ACTIONS
    assert "egress_close" in _STREAM_IO_ACTIONS
    assert "egress_close" in _STREAM_CLOSE_ACTIONS


def test_binary_egress_frame_queues_ordered_send():
    from pawflow_relay._relay_msg_loop import ConnSession
    session = ConnSession.__new__(ConnSession)
    queued = []

    class _Q:
        def put(self, item):
            queued.append(item)
    session._stream_io_queue = lambda sid: _Q()
    session.sock = object()
    session.ws_frame_send = object()
    session._attachments = None
    session._route_binary(encode(CHANNEL_EGRESS, "sid1", b"data"))
    assert queued[0][0] == {"action": "egress_send", "session_id": "sid1",
                            "payload": b"data"}
    assert queued[0][1] is None
