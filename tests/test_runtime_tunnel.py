"""Reverse runtime tunnel: relay listener and server socket-pair end."""

import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from pawflow_relay import _relay_runtime_tunnel as relay_rt
from pawflow_relay.binary_channel import CHANNEL_RUNTIME, decode
from services import runtime_tunnel as server_rt


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class Frames:
    def __init__(self):
        self.items = []
        self.lock = threading.Lock()

    def __call__(self, frame, opcode=0x01):
        with self.lock:
            self.items.append((frame, opcode))

    def json(self):
        with self.lock:
            return [json.loads(f) for f, op in self.items if op == 0x01]

    def binary(self):
        with self.lock:
            return [decode(f) for f, op in self.items if op == 0x02]


def _state():
    return SimpleNamespace(runtime_listener=None, runtime_sessions={})


def test_listener_requires_exec():
    result = relay_rt.runtime_listen(_state(), {}, Frames(), allow_exec=False)
    assert result["ok"] is False and "--allow-exec" in result["error"]


def test_relay_listener_carries_a_connection_both_ways():
    state, frames = _state(), Frames()
    result = relay_rt.runtime_listen(state, {"port": 0}, frames, allow_exec=True)
    assert result["ok"] and result["port"] > 0
    again = relay_rt.runtime_listen(state, {"port": 0}, frames, allow_exec=True)
    assert again["port"] == result["port"]
    try:
        client = socket.create_connection(("127.0.0.1", result["port"]))
        assert _wait(lambda: frames.json())
        sid = frames.json()[0]["session_id"]
        assert frames.json()[0]["type"] == "rt_open"
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert _wait(lambda: frames.binary())
        channel, _op, stream, payload = frames.binary()[0]
        assert (channel, stream) == (CHANNEL_RUNTIME, sid)
        assert payload == b"GET / HTTP/1.1\r\n\r\n"
        assert relay_rt.runtime_send(state, {"session_id": sid,
                                             "payload": b"HTTP/1.1 200"})["ok"]
        assert client.recv(100) == b"HTTP/1.1 200"
        client.close()
        assert _wait(lambda: any(m["type"] == "rt_close" for m in frames.json()))
        assert sid not in state.runtime_sessions
        assert relay_rt.runtime_send(state, {"session_id": sid,
                                             "payload": b"x"})["ok"] is False
    finally:
        state.runtime_listener["sock"].close()


def test_server_end_serves_through_the_http_listener(monkeypatch):
    served = {}

    class FakeServer:
        def process_request(self, sock, address):
            served["sock"], served["address"] = sock, address

    sent = []
    closes = []
    monkeypatch.setattr(server_rt, "_main_http_server", lambda: FakeServer())
    monkeypatch.setattr(server_rt, "_send_to_relay",
                        lambda service, frame, op: sent.append(decode(frame)))
    monkeypatch.setattr(server_rt, "_close_relay_side",
                        lambda service, sid: closes.append(sid))
    service = SimpleNamespace(_service_id="vps1")
    server_rt.handle_open(service, "s1")
    assert served["address"] == ("runtime:vps1", 0)
    assert server_rt.is_runtime_address(served["address"][0])

    server_rt.dispatch_data("vps1", "s1", b"hello")
    assert served["sock"].recv(10) == b"hello"
    served["sock"].sendall(b"world")
    assert _wait(lambda: sent)
    assert sent[0][2:] == ("s1", b"world")

    served["sock"].close()
    assert _wait(lambda: closes == ["s1"])
    assert server_rt.open_session_count() == 0


def test_container_close_ends_the_served_connection(monkeypatch):
    served = {}
    monkeypatch.setattr(server_rt, "_main_http_server", lambda: SimpleNamespace(
        process_request=lambda sock, address: served.update(sock=sock)))
    monkeypatch.setattr(server_rt, "_send_to_relay", lambda *a: None)
    monkeypatch.setattr(server_rt, "_close_relay_side",
                        lambda *a: pytest.fail("relay side already closed"))
    server_rt.handle_open(SimpleNamespace(_service_id="vps1"), "s2")
    server_rt.dispatch_close("vps1", "s2")
    assert served["sock"].recv(10) == b""
    assert server_rt.open_session_count() == 0


def test_runtime_peers_are_internal_but_not_private():
    from core.relay_proxy_auth import is_internal_peer, is_private_ip
    assert is_internal_peer("runtime:vps1")
    assert not is_private_ip("runtime:vps1")
    assert is_internal_peer("172.17.0.2")
    assert not is_internal_peer("203.0.113.7")
    assert not is_internal_peer("")
