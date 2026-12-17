"""LLM egress tunnels: raw TCP connections opened from the user's machine.

An LLM service configured with an egress relay sends its outbound traffic
through PawFlow's CONNECT proxy, which asks this relay to open the TCP
connection instead of the server. The bytes are TLS end to end between the
client (CLI, MITM proxy, Python provider) and the vendor: the relay only
pipes them.

Wire shapes (see ``pawflow_relay.binary_channel``):
  open:  command ``egress_open`` {session_id, host, port, via_host}
  data, both directions: binary frame, CHANNEL_EGRESS, stream id = session id
  close: server -> relay command ``egress_close`` {session_id};
         relay -> server JSON {"type": "egress_close", "session_id": <sid>}

Destinations must resolve to public addresses only: an egress tunnel is for
reaching internet APIs, never the user's LAN or loopback (relay:// URLs exist
for that). The address is resolved where the socket is opened, so DNS also
happens on the user's machine.

With ``via_host`` the connection is opened on the host by the host helper
(relay in Docker) or in this process (native relay). A Docker relay without a
host helper refuses instead of silently egressing from the container.
"""

import ipaddress
import json
import logging
import os
import socket
import sys
import threading

from pawflow_relay.binary_channel import CHANNEL_EGRESS, encode as _encode_binary

_log = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 15
_RECV_SIZE = 65536


def _is_public_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved
                or addr.is_unspecified)


def validate_target(host, port) -> tuple:
    """Return a clean (host, port) or raise ValueError."""
    host = str(host or "").strip().strip("[]")
    if not host or len(host) > 253 or any(c in host for c in " /\\@\r\n"):
        raise ValueError("egress target host is invalid")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError("egress target port is invalid") from None
    if not 1 <= port <= 65535:
        raise ValueError("egress target port is invalid")
    return host, port


def connect_public(host: str, port: int, timeout: float = _CONNECT_TIMEOUT):
    """Resolve ``host`` here and connect to its first reachable public address.

    Raises PermissionError when the name resolves to no public address.
    """
    host, port = validate_target(host, port)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    public = [info for info in infos if _is_public_ip(info[4][0])]
    if not public:
        raise PermissionError(
            f"egress target {host} does not resolve to a public address")
    last = None
    for family, socktype, proto, _canon, sockaddr in public:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            sock.settimeout(None)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise ConnectionError(f"egress connect to {host}:{port} failed: {last}")


def open_host_egress_socket(host_helper: str, token: str, host: str, port: int,
                            timeout: float = _CONNECT_TIMEOUT):
    """Ask the authenticated host helper for a raw TCP pipe to host:port."""
    if not host_helper:
        raise ValueError("Host helper address is missing")
    if not token:
        raise ValueError("Host helper token is missing")
    helper_host, helper_port = host_helper.rsplit(":", 1)
    sock = socket.create_connection((helper_host, int(helper_port)),
                                    timeout=timeout)
    try:
        sock.sendall((json.dumps({
            "action": "egress_connect",
            "host": host,
            "port": int(port),
            "_host_helper_token": token,
        }) + "\n").encode("utf-8"))
        response = bytearray()
        # Byte by byte: anything after the newline already belongs to the
        # tunnel (the vendor's first TLS bytes) and must stay in the socket.
        while not response.endswith(b"\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise ConnectionError("Host helper closed the egress connection")
            response.extend(chunk)
            if len(response) > 65536:
                raise ConnectionError("Host helper egress response is too large")
        result = json.loads(bytes(response))
        if (result.get("type") != "result"
                or result.get("data", {}).get("ok") is not True):
            raise ConnectionError(result.get("error") or "Host egress rejected")
        sock.settimeout(None)
        return sock
    except Exception:
        sock.close()
        raise


def _running_in_docker() -> bool:
    return os.path.exists("/.dockerenv")


def _open_socket(msg, *, allow_local: bool, allow_exec: bool):
    host, port = validate_target(msg.get("host"), msg.get("port"))
    if msg.get("via_host"):
        if not allow_local:
            raise PermissionError(
                "Host egress requires a relay started with --allow-local")
        helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
        if helper:
            return open_host_egress_socket(
                helper, os.environ.get("PAWFLOW_HOST_HELPER_TOKEN", ""),
                host, port)
        if _running_in_docker():
            raise ConnectionError(
                "Host egress requested but the relay's host helper is "
                "unavailable")
        return connect_public(host, port)
    if not allow_exec:
        raise PermissionError("Container egress requires --allow-exec")
    return connect_public(host, port)


def egress_open(state, msg, send_frame, *, allow_local: bool, allow_exec: bool):
    """Open one tunnel and stream what the target sends via ``send_frame``."""
    sid = str(msg.get("session_id") or "")
    if not sid:
        return {"ok": False, "error": "Missing session_id"}
    if sid in state.egress_sessions:
        return {"ok": False, "error": f"Egress session already open: {sid}"}
    try:
        sock = _open_socket(msg, allow_local=allow_local, allow_exec=allow_exec)
    except Exception as exc:
        return {"ok": False, "error": f"egress_open failed: {exc}"}
    state.egress_sessions[sid] = {"sock": sock}

    def _reader():
        try:
            while True:
                data = sock.recv(_RECV_SIZE)
                if not data:
                    break
                # Blocks on a slow server link: that is the backpressure.
                send_frame(_encode_binary(CHANNEL_EGRESS, sid, data), 0x02)
        except OSError:
            _log.debug("egress reader ended", exc_info=True)
        finally:
            _close_session(state, sid)
            try:
                send_frame(json.dumps({
                    "type": "egress_close", "session_id": sid,
                }).encode("utf-8"))
            except Exception:
                _log.debug("egress_close notify failed", exc_info=True)

    reader = threading.Thread(
        target=_reader, name=f"relay-egress-{sid[:8]}", daemon=True)
    state.egress_sessions[sid]["reader"] = reader
    reader.start()
    sys.stderr.write(
        f"[FSRelay] egress {sid[:8]} open to {msg.get('host')}:{msg.get('port')} "
        f"via_host={bool(msg.get('via_host'))}\n")
    return {"ok": True}


def egress_send(state, msg):
    """Write one chunk of client bytes (``payload``) to the tunnel."""
    sid = str(msg.get("session_id") or "")
    sess = state.egress_sessions.get(sid)
    if not sess:
        return {"ok": False, "error": f"Egress session not found: {sid}"}
    try:
        sess["sock"].sendall(bytes(msg.get("payload") or b""))
        return {"ok": True}
    except OSError as exc:
        _close_session(state, sid)
        return {"ok": False, "error": str(exc)}


def _close_session(state, sid: str) -> None:
    sess = state.egress_sessions.pop(sid, None)
    if not sess:
        return
    sock = sess.get("sock")
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def egress_close(state, msg):
    """Close one tunnel (server side ended)."""
    _close_session(state, str(msg.get("session_id") or ""))
    return {"ok": True}
