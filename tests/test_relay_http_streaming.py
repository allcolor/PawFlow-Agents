"""Relay HTTP responses stay chunked and disk-backed end to end."""

import json
import os
import threading
from types import SimpleNamespace

import pytest

from pawflow_relay import _relay_actions
from pawflow_relay import _relay_msg_loop
from pawflow_relay.binary_channel import CHANNEL_HTTP_CHUNK, decode as decode_binary
from pawflow_relay._relay_msg_loop import ConnSession
from pawflow_relay.command_ledger import CommandLedger
from services._relay_http_response import RelayHttpResponseStream


def test_relay_http_proxy_rejects_the_buffering_inline_contract():
    result = _relay_actions.http_proxy({"port": 8765})

    assert result["ok"] is False
    assert "streaming" in result["error"]


def test_relay_http_proxy_reads_and_emits_bounded_chunks(monkeypatch):
    reads = []
    emitted = []

    class _Response:
        status = 200
        reason = "OK"

        def getheaders(self):
            return [("Content-Type", "video/mp4")]

        def read(self, size):
            reads.append(size)
            return b"video-part" if len(reads) == 1 else b""

    class _Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 8765, 300)

        def request(self, method, path, body=None, headers=None):
            assert (method, path, body) == ("GET", "/output.mp4", None)

        def getresponse(self):
            return _Response()

        def close(self):
            return None

    monkeypatch.setattr("http.client.HTTPConnection", _Connection)

    result = _relay_actions.http_proxy(
        {"port": 8765, "method": "GET", "req_path": "/output.mp4"},
        on_output=lambda kind, data: emitted.append((kind, data)))

    assert result["ok"] is True
    assert reads == [64 * 1024, 64 * 1024]
    assert emitted[0][0] == "start"
    assert emitted[1] == ("chunk", b"video-part")
    assert emitted[2] == ("end", None)


def test_relay_message_loop_emits_http_response_frames(monkeypatch):
    sent = []
    # Frames go out on the relay's current connection (command_ledger).
    ledger = CommandLedger()
    ledger.attach(SimpleNamespace(),
                  lambda _sock, frame, opcode=0x01: sent.append((frame, opcode)),
                  threading.Lock())
    monkeypatch.setattr(_relay_msg_loop, "LEDGER", ledger)
    session = ConnSession.__new__(ConnSession)
    session.relay_id = "ws-test"
    session.send_lock = threading.Lock()
    session.inflight_lock = threading.Lock()
    session.inflight_cmds = {"req-http": {"action": "http_proxy"}}
    session.socket_diag = {}

    def execute_command(message, on_output=None):
        assert message["action"] == "http_proxy"
        assert on_output is not None
        on_output("start", {"status": 200, "headers": {}})
        on_output("chunk", b"vnc-html")
        on_output("end", None)
        return {"ok": True}

    session.execute_command = execute_command
    session._run_command(
        {"action": "http_proxy"}, "req-http", SimpleNamespace(),
        lambda _sock, frame: pytest.fail("frames never go to the socket the "
                                         "command arrived on"))

    # start/end/result are JSON text; the body chunk is a raw binary frame.
    assert [opcode for _frame, opcode in sent] == [0x01, 0x02, 0x01, 0x01]
    assert decode_binary(sent[1][0]) == (
        CHANNEL_HTTP_CHUNK, 0, "req-http", b"vnc-html")
    messages = [json.loads(frame.decode("utf-8"))
                for frame, opcode in sent if opcode == 0x01]
    assert [message["type"] for message in messages] == [
        "http_response", "http_response", "result"]
    assert [message.get("kind") for message in messages[:2]] == ["start", "end"]


def test_server_stream_spools_chunks_to_disk_and_removes_the_file():
    payload = b"0123456789" * 1000

    class _Relay:
        def http_proxy_stream(self, *, on_output, **_kwargs):
            on_output("start", {
                "status": 200,
                "headers": {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(payload)),
                },
            })
            for offset in range(0, len(payload), 97):
                on_output("chunk", payload[offset:offset + 97])
            on_output("end", None)
            return {"ok": True}

    stream = RelayHttpResponseStream.for_local_port(
        _Relay(), port=8765, method="GET", req_path="/large.bin",
        headers={}, body=b"").start()
    stream.wait_ready()
    spool_path = stream.spool_path

    assert os.path.exists(spool_path)
    assert "Content-Length" not in stream.headers
    assert b"".join(stream.iter_bytes(chunk_size=113)) == payload
    assert not os.path.exists(spool_path)


def test_server_stream_surfaces_failure_after_headers_and_removes_spool():
    class _Relay:
        def http_proxy_stream(self, *, on_output, **_kwargs):
            on_output("start", {"status": 200, "headers": {}})
            on_output("chunk", b"partial")
            return {"ok": False, "error": "upstream connection broke"}

    stream = RelayHttpResponseStream.for_local_port(
        _Relay(), port=8765, method="GET", req_path="/large.bin",
        headers={}, body=b"").start()
    stream.wait_ready()
    spool_path = stream.spool_path

    with pytest.raises(RuntimeError, match="upstream connection broke"):
        list(stream.iter_bytes())
    assert not os.path.exists(spool_path)


def test_stream_failure_removes_spool_before_runner_returns():
    release_runner = threading.Event()

    class _Relay:
        def http_proxy_stream(self, *, on_output, **_kwargs):
            on_output("start", {"status": 200, "headers": {}})
            on_output("chunk", "text-is-not-a-body-chunk")
            release_runner.wait(2)
            return {"ok": True}

    stream = RelayHttpResponseStream.for_local_port(
        _Relay(), port=8765, method="GET", req_path="/large.bin",
        headers={}, body=b"").start()
    stream.wait_ready()
    spool_path = stream.spool_path

    try:
        with pytest.raises(RuntimeError, match="not raw bytes"):
            list(stream.iter_bytes())
        assert not os.path.exists(spool_path)
        assert not release_runner.is_set()
    finally:
        release_runner.set()


def test_concurrent_cleanup_cannot_return_before_spool_unlink(monkeypatch):
    stream = RelayHttpResponseStream(lambda _on_output: {"ok": True})
    with stream._condition:
        stream._producer_done = True
        stream._consumer_done = True

    unlink_entered = threading.Event()
    release_unlink = threading.Event()
    second_done = threading.Event()
    real_unlink = os.unlink

    def blocking_unlink(path):
        unlink_entered.set()
        assert release_unlink.wait(2)
        real_unlink(path)

    monkeypatch.setattr(
        "services._relay_http_response.os.unlink", blocking_unlink)
    first = threading.Thread(target=stream._cleanup_if_finished)
    second = threading.Thread(
        target=lambda: (stream._cleanup_if_finished(), second_done.set()))
    first.start()
    assert unlink_entered.wait(2)
    second.start()
    try:
        assert not second_done.wait(0.05)
    finally:
        release_unlink.set()
        first.join(2)
        second.join(2)

    assert second_done.is_set()
    assert not os.path.exists(stream.spool_path)
