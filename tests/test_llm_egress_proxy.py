"""PawFlow's CONNECT proxy for LLM egress (services.llm_egress_proxy)."""

import base64
import socket
import threading
import time

import pytest

from core.llm_egress import EgressSettings, mint_token
from services import llm_egress_proxy as proxy


def _auth(settings, user="u1", conv="c1"):
    token = mint_token(user, conv, settings)
    raw = base64.b64encode(f"pawflow:{token}".encode()).decode()
    return f"Proxy-Authorization: Basic {raw}\r\n"


def _connect_head(target, auth=""):
    return (f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n").encode()


def _run(head, client_address=("172.17.0.5", 5000)):
    client, server_side = socket.socketpair()
    worker = threading.Thread(
        target=proxy.handle_proxy_connection,
        args=(server_side, client_address, head), daemon=True)
    worker.start()
    return client, worker


def _read_head(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _read_all(sock, timeout=5):
    sock.settimeout(timeout)
    data = b""
    while True:
        try:
            chunk = sock.recv(4096)
        except (socket.timeout, OSError):
            break
        if not chunk:
            break
        data += chunk
    return data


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


@pytest.mark.parametrize("head,expected", [
    (b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n", True),
    (b"GET http://example.com/x HTTP/1.1\r\n\r\n", True),
    (b"GET /api/ui HTTP/1.1\r\n\r\n", False),
    (b"POST /relay-proxy/x HTTP/1.1\r\n\r\n", False),
    (b"garbage", False),
])
def test_is_proxy_request(head, expected):
    assert proxy.is_proxy_request(head) is expected


def test_absolute_form_rewrite():
    head = (b"GET http://example.com:8080/a?b=1 HTTP/1.1\r\nHost: example.com\r\n"
            b"Proxy-Authorization: Basic x\r\nProxy-Connection: keep-alive\r\n"
            b"Connection: keep-alive\r\nAccept: */*\r\n\r\n")
    host, port, rewritten = proxy._absolute_form(head, "http://example.com:8080/a?b=1")
    assert (host, port) == ("example.com", 8080)
    assert rewritten == (b"GET /a?b=1 HTTP/1.1\r\nHost: example.com\r\n"
                         b"Accept: */*\r\nConnection: close\r\n\r\n")


def test_split_hostport():
    assert proxy._split_hostport("api.x.com:443", 80) == ("api.x.com", 443)
    assert proxy._split_hostport("api.x.com", 443) == ("api.x.com", 443)
    assert proxy._split_hostport("[2606:4700::1]:8443", 443) == ("2606:4700::1", 8443)
    with pytest.raises(ValueError):
        proxy._split_hostport(":443", 443)


def test_public_source_refused():
    client, worker = _run(_connect_head("api.x.com:443", _auth(EgressSettings("R"))),
                          client_address=("8.8.8.8", 1))
    assert _read_head(client).startswith(b"HTTP/1.1 403")
    worker.join(5)


def test_missing_or_bad_token_407():
    client, worker = _run(_connect_head("api.x.com:443"))
    reply = _read_head(client)
    assert reply.startswith(b"HTTP/1.1 407")
    assert b"Proxy-Authenticate: Basic" in reply
    worker.join(5)
    bad = "Proxy-Authorization: Basic " + base64.b64encode(b"pawflow:v1.x.y").decode() + "\r\n"
    client, worker = _run(_connect_head("api.x.com:443", bad))
    assert _read_head(client).startswith(b"HTTP/1.1 407")
    worker.join(5)


def test_relay_unavailable_without_fallback_502(monkeypatch):
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: None)
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: pytest.fail("must not egress from server"))
    client, worker = _run(_connect_head(
        "api.x.com:443", _auth(EgressSettings("R", fallback=False))))
    reply = _read_all(client)
    assert reply.startswith(b"HTTP/1.1 502")
    assert b"relay 'R' is not available" in reply
    worker.join(5)


def test_relay_disconnected_with_fallback_goes_direct(monkeypatch):
    srv, port = _echo_server()

    class _Down:
        _service_id = "R"

        def is_connected(self):
            return False
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: _Down())
    client, worker = _run(_connect_head(
        f"127.0.0.1:{port}", _auth(EgressSettings("R", fallback=True))))
    try:
        assert _read_head(client) == b"HTTP/1.1 200 Connection Established\r\n\r\n"
        client.sendall(b"ping")
        client.settimeout(5)
        assert client.recv(64) == b"echo:ping"
    finally:
        client.close()
        worker.join(5)
        srv.close()


class _FakeRelay:
    """Relay double: egress_open succeeds, frames echo back via dispatch."""

    _service_id = "R"

    def __init__(self, open_error=None):
        self.opened = []
        self.closed = []
        self.open_error = open_error

    def is_connected(self):
        return True

    def _request(self, action, **kwargs):
        assert action == "egress_open"
        assert kwargs["_retry_on_disconnect"] is False
        if self.open_error:
            raise Exception(self.open_error)
        self.opened.append(kwargs)
        return {"ok": True}


def _install_relay_wire(monkeypatch, relay):
    from pawflow_relay.binary_channel import CHANNEL_EGRESS, decode

    def _send_to_relay(_relay, frame, opcode=0x01):
        channel, _op, sid, payload = decode(frame)
        assert channel == CHANNEL_EGRESS and opcode == 0x02
        proxy.dispatch_egress_data("R", sid, b"echo:" + payload)

    def _send_command(_relay, command):
        relay.closed.append(command)
    monkeypatch.setattr("services._relay_ws.send_to_relay", _send_to_relay)
    monkeypatch.setattr("services._relay_ws.send_command_to_relay", _send_command)


def test_tunnel_through_relay(monkeypatch):
    relay = _FakeRelay()
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: relay)
    _install_relay_wire(monkeypatch, relay)
    client, worker = _run(_connect_head(
        "api.anthropic.com:443", _auth(EgressSettings("R", via_host=True))))
    try:
        assert _read_head(client) == b"HTTP/1.1 200 Connection Established\r\n\r\n"
        opened = relay.opened[0]
        assert (opened["host"], opened["port"], opened["via_host"]) == (
            "api.anthropic.com", 443, True)
        client.sendall(b"tls-hello")
        client.settimeout(5)
        assert client.recv(64) == b"echo:tls-hello"
        assert proxy.open_session_count() == 1
        proxy.dispatch_egress_close("R", opened["session_id"])
        assert _read_all(client) == b""
    finally:
        client.close()
        worker.join(5)
    assert proxy.open_session_count() == 0
    assert relay.closed == [{"action": "egress_close",
                             "session_id": opened["session_id"]}]


def test_dispatch_ignores_other_relay(monkeypatch):
    relay = _FakeRelay()
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: relay)
    _install_relay_wire(monkeypatch, relay)
    client, worker = _run(_connect_head("api.x.com:443", _auth(EgressSettings("R"))))
    try:
        _read_head(client)
        sid = relay.opened[0]["session_id"]
        proxy.dispatch_egress_data("Other", sid, b"intruder")
        proxy.dispatch_egress_close("Other", sid)
        client.sendall(b"x")
        client.settimeout(5)
        assert client.recv(64) == b"echo:x"
    finally:
        client.close()
        worker.join(5)


def test_relay_open_failure_without_fallback_502(monkeypatch):
    relay = _FakeRelay(open_error="egress target does not resolve to a public address")
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: relay)
    client, worker = _run(_connect_head("nas.local:443", _auth(EgressSettings("R"))))
    reply = _read_all(client)
    assert reply.startswith(b"HTTP/1.1 502")
    assert b"public address" in reply
    worker.join(5)
    assert proxy.open_session_count() == 0


def test_absolute_form_request_through_relay(monkeypatch):
    relay = _FakeRelay()
    monkeypatch.setattr(proxy, "_resolve_relay", lambda claims: relay)
    _install_relay_wire(monkeypatch, relay)
    head = (b"GET http://example.com/x HTTP/1.1\r\nHost: example.com\r\n"
            + _auth(EgressSettings("R")).encode() + b"\r\n")
    client, worker = _run(head)
    try:
        client.settimeout(5)
        got = b""
        deadline = time.time() + 5
        while b"\r\n\r\n" not in got and time.time() < deadline:
            got += client.recv(4096)
        assert got == (b"echo:GET /x HTTP/1.1\r\nHost: example.com\r\n"
                       b"Connection: close\r\n\r\n")
        assert (relay.opened[0]["host"], relay.opened[0]["port"]) == ("example.com", 80)
    finally:
        client.close()
        worker.join(5)
