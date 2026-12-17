"""``/ws/runtime-fs/<runtime_id>``: the session view of a relay-hosted CLI.

A CLI container running on a relay host mounts its session files from here
(``pawflow_relay.runtime_fs_mount``), through the relay's reverse runtime
tunnel. The first frame registers with the container's runtime token
(``core.cli_runtime.runtime_token``); every later frame is a
``relay_request`` answered by the same handlers a relay's own FUSE view
uses (``sfs.*`` session slots, ``ffs.*`` FileStore, ``skfs.*`` skills),
bound to the token's user.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading

logger = logging.getLogger(__name__)

ROUTE = "/ws/runtime-fs/{runtime_id}"
_FS_TIMEOUT = 10.0
_route_lock = threading.Lock()
_registered_on = None


class RuntimeFsHandlers:
    """The three FS handlers of one runtime, created on first use."""

    def __init__(self, user_id: str, view: str = "sessions", scope: str = ""):
        if not user_id:
            raise ValueError("user_id is required")
        self.user_id = user_id
        self.view = view
        self._session_roots, self._session_slots = session_view_roots(view, scope)
        self._handlers = {}

    def for_method(self, method: str):
        prefix = method.split(".", 1)[0]
        if prefix not in ("sfs", "ffs", "skfs"):
            return None
        if prefix not in self._handlers:
            if prefix == "sfs":
                from services.relay_server_fs import RelayServerFs
                self._handlers[prefix] = RelayServerFs(
                    self.user_id, root_dirs=self._session_roots,
                    slots=self._session_slots)
            elif prefix == "ffs":
                from services.relay_filestore_fs import RelayFileStoreFs
                self._handlers[prefix] = RelayFileStoreFs(self.user_id)
            else:
                from services.relay_skills_fs import RelaySkillsFs
                self._handlers[prefix] = RelaySkillsFs(self.user_id)
        return self._handlers[prefix]

    def handle(self, method: str, args: dict) -> dict:
        handler = self.for_method(method)
        if handler is None:
            return {"error": "ENOSYS", "errno": 38,
                    "message": f"unknown method prefix: {method!r}"}
        return handler.handle(method, args)


_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def session_view_roots(view: str, scope: str = ""):
    """``(root_dirs, slots)`` of a runtime view (``runtime_token.VIEWS``).

    ``root_dirs`` None keeps RelayServerFs's default union of the CLI
    session slots; ``slots`` are exact directories derived from the token's
    signed scope (digests only, never a path).
    """
    if view == "sessions":
        return None, None
    if view == "antigravity":
        from core.antigravity_observer_pool import AntigravityObserverPool
        return {"antigravity": AntigravityObserverPool._base_dir()}, None
    if view == "opencode":
        home, _, runtime = scope.partition(":")
        if not (_DIGEST.match(home) and _DIGEST.match(runtime)):
            raise ValueError("opencode view requires two digests")
        from core.opencode_pool import OpenCodePool
        base = OpenCodePool.base_dir()
        return None, {"home": base / "homes" / home,
                      "runtime": base / "runtimes" / runtime}
    if view == "native-acp":
        # "<digest>": a native CLI home; "opencode:<digest>": the OpenCode
        # auth home that native_cli_home uses for that provider.
        kind, _, digest = scope.rpartition(":")
        if kind not in ("", "opencode") or not _DIGEST.match(digest):
            raise ValueError("native-acp view requires a home digest")
        if kind == "opencode":
            from core.opencode_pool import OpenCodePool
            return None, {"home": OpenCodePool.base_dir() / "homes" / digest}
        from core.native_cli_auth import native_cli_homes_dir
        return None, {"home": native_cli_homes_dir() / digest}
    raise ValueError(f"unknown runtime session view: {view!r}")


def ensure_runtime_fs_route() -> None:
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
            "GET", ROUTE, "runtime-fs", callback=None, ws_handler=handle_ws,
            public=True, private_only=True)
        _registered_on = listener


def handle_ws(sock, path_params, meta) -> None:
    from services.filesystem_service import _attach_sync_sock_to_loop
    runtime_id = str((path_params or {}).get("runtime_id") or "")
    try:
        loop = asyncio.new_event_loop()
        try:
            reader, writer = _attach_sync_sock_to_loop(sock, loop)
            loop.run_until_complete(serve(reader, writer, runtime_id))
        finally:
            loop.close()
    except Exception:
        logger.warning("runtime-fs %s ended with an error", runtime_id[:12],
                       exc_info=True)


async def serve(reader, writer, runtime_id: str) -> None:
    from core.cli_runtime.runtime_token import verify_runtime_token
    from pawflow_relay.binary_channel import (
        CHANNEL_ATTACHMENT, AttachmentAssembler, decode, pack_message)
    from services.filesystem_service import _ws_recv_frame, _ws_send_frame
    opcode, payload = await _ws_recv_frame(reader)
    if opcode != 0x01:
        return
    try:
        reg = json.loads(payload.decode("utf-8"))
    except ValueError:
        return
    claims = (verify_runtime_token(str(reg.get("token") or ""),
                                   runtime_id=runtime_id)
              if reg.get("type") == "register" else None)
    if claims is None:
        await _ws_send_frame(writer, json.dumps(
            {"type": "error", "error": "invalid runtime token"}).encode(), 0x01)
        return
    handlers = RuntimeFsHandlers(claims.user_id, claims.view, claims.scope)
    attachments = AttachmentAssembler()
    send_lock = asyncio.Lock()
    tasks = set()
    loop = asyncio.get_event_loop()

    async def _answer(msg):
        method = str(msg.get("method") or "")
        args = msg.get("args") or {}
        try:
            reply = await asyncio.wait_for(
                loop.run_in_executor(None, handlers.handle, method, args),
                timeout=_FS_TIMEOUT)
        except asyncio.TimeoutError:
            reply = {"error": "EIO", "errno": 5,
                     "message": f"{method} timed out"}
        except Exception as exc:
            reply = {"error": "EIO", "errno": 5,
                     "message": f"{method} failed: {exc}"}
        envelope = {"type": "relay_response",
                    "request_id": msg.get("request_id", ""), **reply}
        async with send_lock:
            for data, op in pack_message(envelope):
                await _ws_send_frame(writer, data, op)

    while True:
        try:
            opcode, payload = await _ws_recv_frame(reader)
        except (asyncio.IncompleteReadError, ConnectionError):
            break
        if opcode in (None, 0x08):
            break
        if opcode == 0x02:
            channel, _op, stream_id, data = decode(payload)
            if channel == CHANNEL_ATTACHMENT:
                attachments.add(stream_id, data)
            continue
        if opcode != 0x01:
            continue
        msg = attachments.resolve(json.loads(payload.decode("utf-8")))
        if msg.get("type") != "relay_request":
            continue
        task = asyncio.ensure_future(_answer(msg))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
