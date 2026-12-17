"""Server end of the reverse runtime tunnel (relay -> PawFlow).

A CLI container on a relay host connects to the relay's runtime listener
(``pawflow_relay._relay_runtime_tunnel``); the relay announces it with
``rt_open`` and streams its bytes on ``CHANNEL_RUNTIME``. Each such
connection is handed to the main HTTP listener through a socket pair, with
the synthetic client address ``runtime:<relay_id>``: never a loopback
address, so no check that trusts 127.0.0.1 or private IPs applies to it.
Routes meant for CLI containers accept that address explicitly
(``core.relay_proxy_auth.is_internal_peer``) and keep requiring their
tokens.
"""

from __future__ import annotations

import logging
import socket
import threading
from typing import Dict, Tuple

logger = logging.getLogger(__name__)

RUNTIME_ADDRESS_PREFIX = "runtime:"
_RECV_SIZE = 65536

_lock = threading.Lock()
_sessions: Dict[Tuple[str, str], socket.socket] = {}


def runtime_address(relay_id: str) -> Tuple[str, int]:
    return (f"{RUNTIME_ADDRESS_PREFIX}{relay_id}", 0)


def is_runtime_address(host: object) -> bool:
    return isinstance(host, str) and host.startswith(RUNTIME_ADDRESS_PREFIX)


def _main_http_server():
    from core.llm_egress import _listener_port
    from services import http_listener_service as _hl_mod
    listener = (getattr(_hl_mod, "_instances", None) or {}).get(_listener_port())
    server = getattr(listener, "_server", None)
    if server is None:
        raise RuntimeError("main HTTP listener is not running")
    return server


def _send_to_relay(service, frame: bytes, opcode: int) -> None:
    from services._relay_ws import send_to_relay
    send_to_relay(service, frame, opcode)


def _close_relay_side(service, sid: str) -> None:
    from services._relay_ws import send_command_to_relay
    try:
        send_command_to_relay(service, {"action": "runtime_close",
                                        "session_id": sid})
    except Exception:
        logger.debug("runtime_close to relay failed", exc_info=True)


def handle_open(service, sid: str) -> None:
    """Serve one tunneled connection as if the listener had accepted it."""
    relay_id = str(getattr(service, "_service_id", "") or "")
    if not sid or not relay_id:
        return
    ours, theirs = socket.socketpair()
    with _lock:
        _sessions[(relay_id, sid)] = ours
    try:
        _main_http_server().process_request(theirs, runtime_address(relay_id))
    except Exception:
        logger.warning("runtime tunnel %s/%s could not be served", relay_id,
                       sid[:8], exc_info=True)
        _forget(relay_id, sid)
        _close_relay_side(service, sid)
        return
    threading.Thread(target=_pump_to_relay, args=(service, relay_id, sid, ours),
                     name=f"runtime-tunnel-{sid[:8]}", daemon=True).start()


def _pump_to_relay(service, relay_id: str, sid: str, sock: socket.socket) -> None:
    from pawflow_relay.binary_channel import CHANNEL_RUNTIME, encode
    try:
        while True:
            data = sock.recv(_RECV_SIZE)
            if not data:
                break
            _send_to_relay(service, encode(CHANNEL_RUNTIME, sid, data), 0x02)
    except OSError:
        logger.debug("runtime tunnel pump ended", exc_info=True)
    finally:
        if _forget(relay_id, sid):
            _close_relay_side(service, sid)


def _forget(relay_id: str, sid: str) -> bool:
    with _lock:
        sock = _sessions.pop((relay_id, sid), None)
    if sock is None:
        return False
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass
    return True


def dispatch_data(relay_id: str, sid: str, payload: bytes) -> None:
    with _lock:
        sock = _sessions.get((relay_id, sid))
    if sock is None:
        return
    try:
        sock.sendall(payload)
    except OSError:
        _forget(relay_id, sid)


def dispatch_close(relay_id: str, sid: str) -> None:
    """The container side closed: end the served connection."""
    _forget(relay_id, sid)


def open_session_count() -> int:
    with _lock:
        return len(_sessions)
