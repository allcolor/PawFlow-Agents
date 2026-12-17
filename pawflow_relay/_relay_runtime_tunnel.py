"""Reverse runtime tunnel: CLI containers on this host calling PawFlow.

When PawFlow runs CLI provider containers on this relay's host
(docs/RELAY_CLI_EXECUTION_PLAN.md), they reach PawFlow at
``pawflow-runtime:<port>``. This module listens on that port and carries
each accepted connection to the server over the relay channel, bytes
unchanged (TLS stays end to end between the container and PawFlow).

Wire shapes (see ``pawflow_relay.binary_channel``):
  listen: server -> relay command ``runtime_listen`` {port?}
          -> {ok, host, port}: the address containers use (``host`` is this
          relay container's IP, or ``host-gateway`` for a native relay)
  open:   relay -> server JSON {"type": "rt_open", "session_id": sid}
  data, both directions: binary frame, CHANNEL_RUNTIME, stream id = sid
  close:  server -> relay command ``runtime_close`` {session_id};
          relay -> server JSON {"type": "rt_close", "session_id": sid}

Running containers is execution: the listener requires ``--allow-exec``.
"""

import json
import logging
import os
import re
import socket
import sys
import threading
import uuid

from pawflow_relay.binary_channel import CHANNEL_RUNTIME, encode as _encode_binary

_log = logging.getLogger(__name__)

DEFAULT_PORT = 19995
_RECV_SIZE = 65536
_USER_SPEC = re.compile(r"^\d{1,10}:\d{1,10}$")
_CONTAINER = re.compile(r"^pf-[A-Za-z0-9_.-]{1,120}$")
_TMUX_SESSIONS = frozenset({"pawflow", "pawflow-agy"})


def validate_attach_argv(argv) -> list:
    """The only command a host terminal may run instead of a shell: attach
    to the tmux of a PawFlow CLI container on this host.

    ``docker exec -it --user <uid:gid> pf-<name> tmux attach -t <session>``
    where ``<session>`` is ``pawflow`` (Claude Code, Codex, hosted MCP) or
    ``pawflow-agy`` (Antigravity).
    """
    if (not isinstance(argv, list) or len(argv) != 10
            or not all(isinstance(a, str) for a in argv)):
        raise ValueError("invalid terminal command")
    if (argv[:4] != ["docker", "exec", "-it", "--user"]
            or not _USER_SPEC.match(argv[4]) or not _CONTAINER.match(argv[5])
            or argv[6:9] != ["tmux", "attach", "-t"]
            or argv[9] not in _TMUX_SESSIONS):
        raise ValueError("terminal command must attach to a PawFlow container")
    return list(argv)


def _advertised_host() -> str:
    """How a sibling container reaches this process."""
    if os.path.exists("/.dockerenv"):
        # CLI containers start on the default bridge, like this container.
        return socket.gethostbyname(socket.gethostname())
    # Native relay: Docker maps host-gateway to this host (Docker Desktop:
    # the host; Linux/WSL engine: the bridge gateway).
    return "host-gateway"


def runtime_listen(state, msg, send_frame, *, allow_exec: bool):
    if not allow_exec:
        return {"ok": False,
                "error": "CLI runtime tunnel requires a relay started with --allow-exec"}
    listener = getattr(state, "runtime_listener", None)
    if listener is not None:
        return {"ok": True, "host": listener["host"], "port": listener["port"]}
    try:
        port = int(msg.get("port") or os.environ.get(
            "PAWFLOW_RELAY_RUNTIME_PORT", DEFAULT_PORT))
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid runtime tunnel port"}
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("0.0.0.0", port))  # nosec B104 - reached by sibling containers.
        server.listen(64)
        port = server.getsockname()[1]
    except OSError as exc:
        server.close()
        return {"ok": False, "error": f"runtime tunnel listen on {port} failed: {exc}"}
    host = _advertised_host()
    state.runtime_listener = {"sock": server, "host": host, "port": port}
    threading.Thread(target=_accept_loop, args=(state, server, send_frame),
                     name="relay-runtime-accept", daemon=True).start()
    sys.stderr.write(f"[FSRelay] runtime tunnel listening on {host}:{port}\n")
    return {"ok": True, "host": host, "port": port}


def _accept_loop(state, server, send_frame):
    while True:
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        sid = uuid.uuid4().hex
        state.runtime_sessions[sid] = {"sock": conn}
        try:
            send_frame(json.dumps({"type": "rt_open",
                                   "session_id": sid}).encode("utf-8"))
        except Exception:
            _log.debug("rt_open notify failed", exc_info=True)
            _close_session(state, sid)
            continue
        threading.Thread(target=_reader, args=(state, sid, conn, send_frame),
                         name=f"relay-runtime-{sid[:8]}", daemon=True).start()


def _reader(state, sid, conn, send_frame):
    try:
        while True:
            data = conn.recv(_RECV_SIZE)
            if not data:
                break
            send_frame(_encode_binary(CHANNEL_RUNTIME, sid, data), 0x02)
    except OSError:
        _log.debug("runtime tunnel reader ended", exc_info=True)
    finally:
        if _close_session(state, sid):
            try:
                send_frame(json.dumps({"type": "rt_close",
                                       "session_id": sid}).encode("utf-8"))
            except Exception:
                _log.debug("rt_close notify failed", exc_info=True)


def _close_session(state, sid) -> bool:
    session = state.runtime_sessions.pop(sid, None)
    if session is None:
        return False
    sock = session["sock"]
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass
    return True


def runtime_send(state, msg):
    session = state.runtime_sessions.get(str(msg.get("session_id") or ""))
    if session is None:
        return {"ok": False, "error": "unknown runtime session"}
    try:
        session["sock"].sendall(msg.get("payload") or b"")
    except OSError as exc:
        _close_session(state, str(msg.get("session_id")))
        return {"ok": False, "error": f"runtime send failed: {exc}"}
    return {"ok": True}


def runtime_close(state, msg):
    _close_session(state, str(msg.get("session_id") or ""))
    return {"ok": True}
