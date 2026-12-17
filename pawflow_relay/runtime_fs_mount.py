"""Session view inside a CLI container running on a relay host.

Runs as root in the container before the CLI starts
(docs/RELAY_CLI_EXECUTION_PLAN.md, section 5):

    python3 -m pawflow_relay.runtime_fs_mount \
        --url wss://pawflow-runtime:19995/ws/runtime-fs/<runtime_id> \
        --user-slot /cc_sessions_host/<user> --sentinel /run/pawflow-fs-ready

The runtime token comes from ``PAWFLOW_RUNTIME_TOKEN``. The agent opens a
WebSocket to PawFlow through the relay's reverse tunnel, mounts the same
combined FUSE view a relay container mounts (``sfs``/``ffs``/``skfs``), and
exposes it where the server-side pools bind their files: the user's session
slot, ``/filestore`` and ``/skills``. A lost connection makes requests fail
with EIO until it reconnects; it never exposes an empty directory.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import ssl
import sys
import threading
import time
from urllib.parse import urlparse

from pawflow_relay._relay_ws_proto import encode_masked_frame, read_ws_frame
from pawflow_relay.binary_channel import (
    CHANNEL_ATTACHMENT, AttachmentAssembler, decode)
from pawflow_relay.server_fs_client import ServerFsClient, SwappableServerFsClient

COMBINED_ROOT = "/run/pawflow-combined-fs"
_RECONNECT_DELAY = 2.0


def _log(text: str) -> None:
    sys.stderr.write(f"[runtime-fs] {text}\n")
    sys.stderr.flush()


def open_websocket(url: str, token: str, timeout: float = 15.0):
    """Connect, upgrade and register; returns the connected socket."""
    parsed = urlparse(url)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise ValueError(f"invalid runtime-fs URL: {url}")
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
    if parsed.scheme == "wss":
        context = ssl.create_default_context()
        # The internal hop: the token is the credential (plan, section 7).
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        sock = context.wrap_socket(sock, server_hostname=parsed.hostname)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((
        f"GET {parsed.path} HTTP/1.1\r\nHost: {parsed.netloc}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    ).encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("runtime-fs upgrade closed")
        head += chunk
        if len(head) > 16384:
            raise ConnectionError("runtime-fs upgrade response too large")
    if b" 101 " not in head.split(b"\r\n", 1)[0]:
        raise ConnectionError(head.split(b"\r\n", 1)[0].decode("latin-1"))
    sock.settimeout(None)
    sock.sendall(encode_masked_frame(0x01, json.dumps(
        {"type": "register", "token": token}).encode()))
    return sock


class Connection:
    """One WebSocket: a ServerFsClient over it and its receive loop."""

    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.client = ServerFsClient(self._send, self.lock)
        self.closed = threading.Event()

    def _send(self, payload, opcode=0x01):
        self.sock.sendall(encode_masked_frame(opcode, payload))

    def receive_loop(self) -> None:
        attachments = AttachmentAssembler()
        try:
            while True:
                frame = read_ws_frame(self.sock)
                if frame is None or frame.op == 0x08:
                    break
                if frame.op == 0x02:
                    channel, _op, stream_id, payload = decode(frame.payload)
                    if channel == CHANNEL_ATTACHMENT:
                        attachments.add(stream_id, payload)
                    continue
                if frame.op != 0x01:
                    continue
                msg = attachments.resolve(json.loads(frame.payload))
                if msg.get("type") == "relay_response":
                    self.client.dispatch_response(msg)
        except (OSError, ValueError) as exc:
            _log(f"connection lost: {exc}")
        finally:
            self.client.cancel_all("runtime-fs connection lost")
            self.closed.set()
            try:
                self.sock.close()
            except OSError:
                pass


def _link(target: str, path: str) -> None:
    """Expose ``target`` at ``path`` (replacing an empty placeholder)."""
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.isdir(path):
        os.rmdir(path)  # only ever an empty placeholder
    os.makedirs(os.path.dirname(path) or "/", exist_ok=True)
    os.symlink(target, path)


def run(url: str, token: str, user_slot: str, sentinel: str,
        filestore: str = "/filestore", skills: str = "/skills") -> None:
    from pawflow_relay.combined_fs import CombinedServerFsMount
    swaps = [SwappableServerFsClient() for _ in range(3)]
    connection = Connection(open_websocket(url, token))
    for swap in swaps:
        swap.set_inner(connection.client)
    threading.Thread(target=connection.receive_loop, daemon=True).start()
    mount = CombinedServerFsMount(COMBINED_ROOT, *swaps, allow_other=True,
                                  fsname="pawflow-runtime-fs")
    mount.start()
    _link(f"{COMBINED_ROOT}/cc_sessions", user_slot)
    _link(f"{COMBINED_ROOT}/filestore", filestore)
    _link(f"{COMBINED_ROOT}/skills", skills)
    os.listdir(user_slot)  # the view answers before the CLI starts
    with open(sentinel, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    _log(f"mounted at {user_slot}")
    while True:
        connection.closed.wait()
        while True:
            time.sleep(_RECONNECT_DELAY)
            try:
                connection = Connection(open_websocket(url, token))
            except Exception as exc:
                _log(f"reconnect failed: {exc}")
                continue
            for swap in swaps:
                swap.set_inner(connection.client)
            threading.Thread(target=connection.receive_loop, daemon=True).start()
            _log("reconnected")
            break


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--user-slot", required=True)
    parser.add_argument("--sentinel", default="/run/pawflow-fs-ready")
    args = parser.parse_args(argv)
    token = os.environ.get("PAWFLOW_RUNTIME_TOKEN", "")
    if not token:
        _log("PAWFLOW_RUNTIME_TOKEN is required")
        return 2
    try:
        run(args.url, token, args.user_slot, args.sentinel)
    except Exception as exc:
        _log(f"failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
