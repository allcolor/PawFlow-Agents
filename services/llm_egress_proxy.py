"""PawFlow's HTTP proxy for LLM egress through a user's relay.

Served on the main HTTP listener: ``_http_server`` hands every plain-text
proxy request (``CONNECT host:port`` or an absolute-form ``GET http://...``)
here with the raw socket. The client authenticates with
``Proxy-Authorization: Basic pawflow:<token>`` (``core.llm_egress``); the
token names the relay and whether a failure may fall back to a direct
connection from the server.

Only private source addresses are served: the proxy is for CLI containers and
the PawFlow process, never the internet.

The tunnel's bytes cross the relay link as ``CHANNEL_EGRESS`` binary frames;
the relay side is ``pawflow_relay._relay_egress``.
"""

from __future__ import annotations

import base64
import logging
import socket
import threading
import uuid
from typing import Dict, Tuple

from services._browser_sink import BrowserSink

logger = logging.getLogger(__name__)

_RECV_SIZE = 65536
_OPEN_TIMEOUT = 30
_DIRECT_CONNECT_TIMEOUT = 15

_sessions: Dict[str, dict] = {}
_lock = threading.Lock()


def is_proxy_request(head: bytes) -> bool:
    """True for a request line PawFlow serves as a forward proxy."""
    line = head.split(b"\r\n", 1)[0]
    parts = line.split(b" ")
    if len(parts) < 3:
        return False
    if parts[0] == b"CONNECT":
        return True
    return parts[1].lower().startswith(b"http://")


def _parse_head(data: bytes) -> Tuple[str, str, dict, bytes, bytes]:
    """Split (method, target, headers, head bytes, leftover)."""
    end = data.index(b"\r\n\r\n") + 4
    head, leftover = data[:end], data[end:]
    lines = head[:-4].decode("latin-1").split("\r\n")
    method, target, _version = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return method, target, headers, head, leftover


def _split_hostport(value: str, default_port: int) -> Tuple[str, int]:
    value = value.strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif value.count(":") == 1:
        host, port = value.split(":", 1)
    else:
        host, port = value, ""
    port_num = int(port) if port else default_port
    if not host or not 1 <= port_num <= 65535:
        raise ValueError(f"invalid proxy target {value!r}")
    return host, port_num


def _absolute_form(head: bytes, target: str) -> Tuple[str, int, bytes]:
    """Rewrite an absolute-form request head to origin-form.

    ``Connection: close`` is forced: the client may send its next request on
    this connection to another host, which this one-upstream tunnel cannot
    serve.
    """
    from urllib.parse import urlsplit
    parts = urlsplit(target)
    host, port = _split_hostport(parts.netloc.rsplit("@", 1)[-1], 80)
    origin = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    lines = head[:-4].decode("latin-1").split("\r\n")
    method, _target, version = lines[0].split(" ", 2)
    kept = [f"{method} {origin} {version}"]
    for line in lines[1:]:
        name = line.split(":", 1)[0].strip().lower()
        if name in ("proxy-authorization", "proxy-connection", "connection",
                    "keep-alive"):
            continue
        kept.append(line)
    kept.append("Connection: close")
    return host, port, ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


def _token_from(headers: dict) -> str:
    value = headers.get("proxy-authorization", "")
    scheme, _, encoded = value.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return ""
    try:
        decoded = base64.b64decode(encoded.strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""
    _user, _, password = decoded.partition(":")
    return password


def _reply_bytes(status: str, message: str = "", extra: str = "") -> bytes:
    body = message.encode("utf-8")
    return (
        f"HTTP/1.1 {status}\r\n{extra}"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("latin-1") + body


def _reply(sock, status: str, message: str = "", extra: str = "") -> None:
    try:
        sock.sendall(_reply_bytes(status, message, extra))
    except OSError:
        logger.debug("egress proxy reply failed", exc_info=True)


def _close(sock) -> None:
    try:
        sock.close()
    except OSError:
        pass


def _resolve_relay(claims):
    from core.service_registry import ServiceRegistry
    try:
        return ServiceRegistry.get_instance().resolve(
            claims.relay_id, user_id=claims.user_id, conv_id=claims.conv_id)
    except Exception:
        logger.debug("egress relay resolve failed", exc_info=True)
        return None


class _RelayTunnel:
    """Client bytes go to the relay as CHANNEL_EGRESS frames."""

    def __init__(self, relay, sid: str):
        self.relay = relay
        self.sid = sid

    def send(self, data: bytes) -> bool:
        from pawflow_relay.binary_channel import CHANNEL_EGRESS, encode
        from services._relay_ws import send_to_relay
        if not self.relay.is_connected():
            return False
        # Waits for the frame to be written: backpressure on a slow link.
        send_to_relay(self.relay, encode(CHANNEL_EGRESS, self.sid, data), 0x02)
        return True

    def close(self) -> None:
        from services._relay_ws import send_command_to_relay
        try:
            send_command_to_relay(self.relay, {
                "action": "egress_close", "session_id": self.sid})
        except Exception:
            logger.debug("egress_close to relay failed", exc_info=True)


class _DirectTunnel:
    """Fallback: the server connects itself; a reader feeds the sink."""

    def __init__(self, upstream, sink: BrowserSink, sid: str):
        self.upstream = upstream
        threading.Thread(target=self._read, args=(sink,),
                         name=f"egress-direct-{sid[:8]}", daemon=True).start()

    def _read(self, sink: BrowserSink) -> None:
        try:
            while True:
                data = self.upstream.recv(_RECV_SIZE)
                if not data or not sink.send(data):
                    break
        except OSError:
            pass
        sink.finish()

    def send(self, data: bytes) -> bool:
        try:
            self.upstream.sendall(data)
            return True
        except OSError:
            return False

    def close(self) -> None:
        try:
            self.upstream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        _close(self.upstream)


def _open_tunnel(claims, host: str, port: int, sid: str, sink: BrowserSink):
    """Open through the relay; on failure fall back only when allowed."""
    relay = _resolve_relay(claims)
    error = ""
    if relay is None or not hasattr(relay, "is_connected"):
        error = f"relay '{claims.relay_id}' is not available"
    elif not relay.is_connected():
        error = f"relay '{claims.relay_id}' is not connected"
    else:
        with _lock:
            _sessions[sid] = {"relay_id": getattr(relay, "_service_id", ""),
                              "sink": sink}
        try:
            relay._request(
                "egress_open", session_id=sid, host=host, port=port,
                via_host=claims.via_host, _retry_on_disconnect=False,
                _request_timeout=_OPEN_TIMEOUT)
            return _RelayTunnel(relay, sid), "relay"
        except Exception as exc:
            with _lock:
                _sessions.pop(sid, None)
            error = f"relay '{claims.relay_id}' could not open {host}:{port}: {exc}"
    if not claims.fallback:
        raise ConnectionError(error)
    logger.warning("LLM egress fallback to direct connection: %s", error)
    upstream = socket.create_connection((host, port),
                                        timeout=_DIRECT_CONNECT_TIMEOUT)
    upstream.settimeout(None)
    return _DirectTunnel(upstream, sink, sid), "direct-fallback"


def handle_proxy_connection(sock, client_address, data: bytes) -> None:
    """Serve one proxy connection on ``sock``; the socket is closed when done.

    Before the tunnel exists this function replies and closes; afterwards the
    tunnel's sink owns the socket and closes it once its queue is flushed.
    """
    from core.llm_egress import verify_token
    from core.relay_proxy_auth import is_internal_peer

    src_ip = client_address[0] if client_address else ""

    def _refuse(status: str, message: str, extra: str = "") -> None:
        _reply(sock, status, message, extra)
        _close(sock)

    if not is_internal_peer(src_ip):
        logger.warning("egress proxy: rejected public source %s", src_ip)
        _refuse("403 Forbidden", "egress proxy is private")
        return
    try:
        method, target, headers, head, leftover = _parse_head(data)
    except ValueError:
        _refuse("400 Bad Request", "malformed proxy request")
        return
    claims = verify_token(_token_from(headers))
    if claims is None:
        _refuse("407 Proxy Authentication Required",
                "invalid PawFlow egress token",
                'Proxy-Authenticate: Basic realm="pawflow-egress"\r\n')
        return
    try:
        if method == "CONNECT":
            host, port = _split_hostport(target, 443)
            first = leftover
        else:
            host, port, rewritten = _absolute_form(head, target)
            first = rewritten + leftover
    except ValueError as exc:
        _refuse("400 Bad Request", str(exc))
        return
    _serve(sock, claims, method, host, port, first)


def _serve(sock, claims, method: str, host: str, port: int,
           first: bytes) -> None:
    sid = uuid.uuid4().hex
    sink = BrowserSink(sock, f"egress-{sid[:8]}")
    try:
        tunnel, mode = _open_tunnel(claims, host, port, sid, sink)
    except Exception as exc:
        logger.warning(
            "LLM egress refused user=%s conv=%s relay=%s target=%s:%d: %s",
            claims.user_id, claims.conv_id, claims.relay_id, host, port, exc)
        sink.finish(_reply_bytes("502 Bad Gateway", f"PawFlow egress relay: {exc}"))
        return
    logger.info(
        "LLM egress open user=%s conv=%s relay=%s target=%s:%d mode=%s via_host=%s",
        claims.user_id, claims.conv_id, claims.relay_id, host, port, mode,
        claims.via_host)
    try:
        if method == "CONNECT":
            sink.send(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if first and not tunnel.send(first):
            return
        while not sink.closed:
            try:
                data = sock.recv(_RECV_SIZE)
            except OSError:
                break
            if not data or not tunnel.send(data):
                break
    finally:
        with _lock:
            _sessions.pop(sid, None)
        tunnel.close()
        sink.finish()


def dispatch_egress_data(relay_id: str, sid: str, payload: bytes) -> None:
    """Relay -> client bytes (called on the relay connection's loop)."""
    with _lock:
        sess = _sessions.get(sid)
    if not sess or sess["relay_id"] != relay_id:
        return
    sess["sink"].send(payload)


def dispatch_egress_close(relay_id: str, sid: str) -> None:
    """The relay's side of the tunnel ended: flush, then close the client."""
    with _lock:
        sess = _sessions.get(sid)
        if not sess or sess["relay_id"] != relay_id:
            return
        _sessions.pop(sid, None)
    sess["sink"].finish()


def open_session_count() -> int:
    """Live relay tunnels (diagnostics, tests)."""
    with _lock:
        return len(_sessions)
