"""Session view of relay-hosted CLI containers: endpoint and mount agent."""

import asyncio
import json
import socket
import threading
from types import SimpleNamespace

import pytest

from pawflow_relay._relay_ws_proto import encode_masked_frame, read_ws_frame
from services import runtime_fs_endpoint as endpoint


def _serve_in_thread(server_sock, runtime_id):
    def _run():
        loop = asyncio.new_event_loop()
        try:
            async def _main():
                reader, writer = await asyncio.open_connection(sock=server_sock)
                await endpoint.serve(reader, writer, runtime_id)
                writer.close()
            loop.run_until_complete(_main())
        finally:
            loop.close()
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread


def _send(sock, obj):
    sock.sendall(encode_masked_frame(0x01, json.dumps(obj).encode()))


def test_invalid_token_is_refused(monkeypatch):
    import core.cli_runtime.runtime_token as rt
    monkeypatch.setattr(rt, "verify_runtime_token", lambda *a, **k: None)
    client, server = socket.socketpair()
    thread = _serve_in_thread(server, "rt-1")
    _send(client, {"type": "register", "token": "bad"})
    frame = read_ws_frame(client)
    assert json.loads(frame.payload)["error"] == "invalid runtime token"
    thread.join(5)
    assert not thread.is_alive()


def test_requests_are_answered_for_the_token_user(monkeypatch):
    import core.cli_runtime.runtime_token as rt
    seen = {}
    monkeypatch.setattr(
        rt, "verify_runtime_token",
        lambda token, runtime_id="": SimpleNamespace(user_id="alice",
                                                     view="sessions", scope="")
        if (token, runtime_id) == ("good", "rt-1") else None)

    def fake_handle(self, method, args):
        seen.update(user=self.user_id, method=method, args=args)
        return {"data": {"size": 3}}

    monkeypatch.setattr(endpoint.RuntimeFsHandlers, "handle", fake_handle)
    client, server = socket.socketpair()
    thread = _serve_in_thread(server, "rt-1")
    _send(client, {"type": "register", "token": "good"})
    _send(client, {"type": "relay_request", "request_id": "r1",
                   "method": "sfs.getattr", "args": {"path": "c1/a"}})
    reply = json.loads(read_ws_frame(client).payload)
    assert reply == {"type": "relay_response", "request_id": "r1",
                     "data": {"size": 3}}
    assert seen == {"user": "alice", "method": "sfs.getattr",
                    "args": {"path": "c1/a"}}
    client.close()
    thread.join(5)
    assert not thread.is_alive()


def test_unknown_prefix_is_enosys():
    handlers = endpoint.RuntimeFsHandlers("alice")
    assert handlers.handle("tool.read", {})["error"] == "ENOSYS"
    with pytest.raises(ValueError):
        endpoint.RuntimeFsHandlers("")


def test_session_views_map_to_fixed_roots(monkeypatch, tmp_path):
    import core.paths as paths
    for name in ("CLAUDE_SESSIONS_DIR", "CODEX_SESSIONS_DIR",
                 "GEMINI_SESSIONS_DIR"):
        monkeypatch.setattr(paths, name, tmp_path / name)
    monkeypatch.setattr(paths, "RUNTIME_DIR", tmp_path / "rt")
    union = endpoint.RuntimeFsHandlers("alice").for_method("sfs.getattr")
    assert set(union._roots) == {"claude", "codex", "gemini"}
    agy = endpoint.RuntimeFsHandlers("alice", "antigravity").for_method(
        "sfs.getattr")
    assert list(agy._roots) == ["antigravity"]
    assert agy._roots["antigravity"][0] == (
        tmp_path / "rt" / "sessions" / "antigravity-observer" / "alice")
    with pytest.raises(ValueError):
        endpoint.RuntimeFsHandlers("alice", "other")


def test_mount_agent_websocket_handshake_and_register():
    from pawflow_relay.runtime_fs_mount import open_websocket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    got = {}

    def _server():
        conn, _ = listener.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(1)
        got["head"] = head.decode()
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n"
                     b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        got["register"] = json.loads(read_ws_frame(conn).payload)
        conn.close()

    thread = threading.Thread(target=_server, daemon=True)
    thread.start()
    sock = open_websocket(f"ws://127.0.0.1:{port}/ws/runtime-fs/rt-1", "tok")
    thread.join(5)
    sock.close()
    listener.close()
    assert got["head"].startswith("GET /ws/runtime-fs/rt-1 HTTP/1.1")
    assert got["register"] == {"type": "register", "token": "tok"}


def test_mount_agent_rejects_a_refused_upgrade():
    from pawflow_relay.runtime_fs_mount import open_websocket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def _server():
        conn, _ = listener.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        conn.close()

    threading.Thread(target=_server, daemon=True).start()
    with pytest.raises(ConnectionError, match="403"):
        open_websocket(f"ws://127.0.0.1:{port}/ws/runtime-fs/x", "tok")
    listener.close()
