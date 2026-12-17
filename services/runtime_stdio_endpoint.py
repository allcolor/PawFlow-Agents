"""``/ws/runtime-stdio/<stream_id>``: process streams of relay-hosted CLIs.

The dial-back agent of a long-lived CLI process in a relay-hosted container
(``pawflow_relay.stdio_dialback``) connects here through the relay's reverse
runtime tunnel. The first frame registers with the stream's single-use
secret; the connection is then handed to the waiting
``core.cli_runtime.relay_stdio.RelayStdioProcess``, which pumps the streams
until the command exits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

logger = logging.getLogger(__name__)

ROUTE = "/ws/runtime-stdio/{stream_id}"
_route_lock = threading.Lock()
_registered_on = None


def ensure_runtime_stdio_route() -> None:
    """Register the route on the main listener once."""
    global _registered_on
    from core.llm_egress import _listener_port
    from services import http_listener_service as _hl_mod
    listener = (getattr(_hl_mod, "_instances", None) or {}).get(_listener_port())
    if listener is None:
        raise RuntimeError("main HTTP listener is not running")
    with _route_lock:
        if _registered_on is listener:
            return
        listener.register_route(
            "GET", ROUTE, "runtime-stdio", callback=None, ws_handler=handle_ws,
            public=True, private_only=True)
        _registered_on = listener


def handle_ws(sock, path_params, meta) -> None:
    from services.filesystem_service import _attach_sync_sock_to_loop
    stream_id = str((path_params or {}).get("stream_id") or "")
    try:
        loop = asyncio.new_event_loop()
        try:
            reader, writer = _attach_sync_sock_to_loop(sock, loop)
            loop.run_until_complete(serve(reader, writer, stream_id))
        finally:
            loop.close()
    except Exception:
        logger.warning("runtime-stdio %s ended with an error", stream_id[:12],
                       exc_info=True)


async def serve(reader, writer, stream_id: str) -> None:
    from core.cli_runtime.relay_stdio import claim
    from services.filesystem_service import _ws_recv_frame, _ws_send_frame
    opcode, payload = await _ws_recv_frame(reader)
    if opcode != 0x01:
        return
    try:
        reg = json.loads(payload.decode("utf-8"))
    except ValueError:
        return
    proc = (claim(stream_id, str(reg.get("token") or ""))
            if isinstance(reg, dict) and reg.get("type") == "register" else None)
    if proc is None:
        await _ws_send_frame(writer, json.dumps(
            {"type": "error", "error": "invalid stream token"}).encode(), 0x01)
        return
    await proc.serve(reader, writer)
