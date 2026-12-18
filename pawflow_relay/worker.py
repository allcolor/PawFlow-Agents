"""PawFlow relay — worker-side WS protocol, action dispatch.

This module is the body of the relay worker. It runs either natively on
the user's host or inside the relay Docker container; in both cases
`pawflow_relay/` is on the Python path (mounted alongside the launcher
script in the container; importable via the source tree on the host).

The per-action handlers live in sibling modules — `_relay_terminal`,
`_relay_codeserver`, `_relay_desktop`, `_relay_actions` — and the
connection drives them through the `_execute_command` dispatcher.

Public entry points:
    _ws_connect(url, token, secret, relay_id, root_dir, readonly, ...)
    _is_allowed_tmp_path(path)

Stdlib-only plus the in-tools sibling modules fs_common / fs_actions /
fs_exec / fs_screen / fs_mcp / fs_http, which are imported lazily where
needed so this module can be introspected without pulling in the whole
world.
"""
import logging

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from pawflow_relay.auth import (
    forward_to_host_helper as _forward_to_host_helper,
    probe_host_helper as _probe_host_helper,
)



# ── Path allowlist (outside root_dir) ─────────────────────────────
#
# The relay is a filesystem sandbox bounded by --dir (root_dir). But
# a few absolute path prefixes are safe to allow through even when
# they don't live under the root: system temp dirs. They are local to
# the container/process, opaque to the host, and blocking them just
# breaks legitimate ephemeral writes (test fixtures, scratch files,
# commit message files, editor swap files).

def _tmp_allowlist():
    dirs = ["/tmp", "/var/tmp"]  # nosec B108 - explicit temp-dir allowlist for relay sandbox.
    try:
        dirs.append(tempfile.gettempdir())
    except Exception:
        logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
    # Resolve + dedup
    resolved = []
    seen = set()
    for d in dirs:
        try:
            rd = str(Path(d).resolve())
        except Exception:
            logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            continue
        if rd not in seen:
            seen.add(rd)
            resolved.append(rd)
    return resolved


_TMP_ALLOWLIST = _tmp_allowlist()


# ── In-flight subprocess registry ───────────────────────────────────
# Lives in `pawflow_relay.proc_registry` to avoid a circular import
# with the action handlers (fs_actions/fs_exec/...). Re-exported here
# so call sites that already import from `worker` don't have to change.
from pawflow_relay.proc_registry import (  # noqa: E402,F401
    kill_inflight_proc,  # re-exported for external `from worker import` callers
)
from pawflow_relay._relay_state import RelayWorkerState  # noqa: E402
from pawflow_relay._relay_children import (  # noqa: E402
    ChildRelayManager, ChildRelayConfig, DockerEnv,
)
from pawflow_relay._relay_terminal import TerminalManager  # noqa: E402
from pawflow_relay._relay_dispatch import (  # noqa: E402
    DispatchCtx,
    execute_command as _dispatch_execute,
)
from pawflow_relay._relay_fs_setup import setup_combined_fs as _setup_combined_fs  # noqa: E402
from pawflow_relay._relay_conn import (  # noqa: E402
    connect_and_handshake as _connect_and_handshake,
    shutdown_socket as _shutdown_socket,
)
from pawflow_relay._relay_session import (  # noqa: E402
    build_connection_params as _build_connection_params,
    attach_fuse_clients as _attach_fuse_clients,
    detach_fuse_clients as _detach_fuse_clients,
)
from pawflow_relay._relay_msg_loop import ConnContext, ConnSession  # noqa: E402

#: Zero means no ceiling: each command gets its own thread. The relay is a shared
#: execution surface -- several agents' tool calls and the user's own UI actions
#: -- and a fixed number of workers made it a bottleneck: long commands kept
#: every worker busy, an ``open_terminal`` waited 188s, and other agents' calls
#: ran into ``Relay timeout for exec`` while the relay was in fact healthy. A
#: ceiling is the operator's to set (``PAWFLOW_RELAY_COMMAND_WORKERS``), never an
#: implicit one.
_UNCAPPED_COMMAND_WORKERS = 0


def _command_pool_workers() -> int:
    """Resolve the relay command ceiling; 0 means no ceiling."""
    raw = (os.environ.get("PAWFLOW_RELAY_COMMAND_WORKERS") or "").strip()
    if not raw:
        return _UNCAPPED_COMMAND_WORKERS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        sys.stderr.write(
            f"[FSRelay] PAWFLOW_RELAY_COMMAND_WORKERS={raw!r} is not a worker "
            f"count; running every command on its own thread\n")
        return _UNCAPPED_COMMAND_WORKERS
    return value


#: How long the relay tolerates a silent socket before forcing a reconnect.
#: A default, not a policy: ``PAWFLOW_RELAY_DEAD_TIMEOUT`` overrides it and the
#: value in force is printed at startup.
_DEFAULT_DEAD_TIMEOUT = 90.0


def _env_seconds(name: str, default: float) -> float:
    """Resolve a duration in seconds from the environment, reporting a bad one."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        sys.stderr.write(
            f"[FSRelay] {name}={raw!r} is not a duration in seconds; "
            f"using {default:g}\n")
        return default
    return value


#: The desktop app asks for every in-flight call to be killed by creating this
#: file in the runtime root the worker shares with it. It is the operator's
#: lever when the relay is busy with calls that no longer have a reason to run.
_OPERATOR_KILL_FILE = "kill_inflight"
_OPERATOR_KILL_RESULT_FILE = "kill_inflight.result"


def _operator_kill_path(filename: str = _OPERATOR_KILL_FILE):
    """Where the desktop app leaves a request, or None when unconfigured."""
    root = (os.environ.get("PAWFLOW_RELAY_RUNTIME_ROOT") or "").strip()
    return (Path(root) / filename) if root else None


def _watch_operator_kill(stop_event) -> None:
    """Honour the desktop app's kill request while this relay runs.

    Polling a file is what works on Windows, where the app cannot send the
    worker a signal; one second of latency is nothing next to the calls the
    operator is trying to stop. The result is written back so the button can
    say what happened.
    """
    from pawflow_relay.proc_registry import kill_all_inflight

    request = _operator_kill_path()
    if request is None:
        return
    while not stop_event.wait(1.0):
        try:
            if not request.exists():
                continue
            request.unlink()
        except OSError:
            continue
        try:
            killed = kill_all_inflight()
        except Exception as exc:  # the lever must never take the relay down
            sys.stderr.write(f"[FSRelay] kill in-flight failed: {exc}\n")
            continue
        sys.stderr.write(
            f"[FSRelay] Operator asked to kill in-flight calls: {killed} killed\n")
        result = _operator_kill_path(_OPERATOR_KILL_RESULT_FILE)
        if result is not None:
            try:
                result.write_text(str(killed), encoding="utf-8")
            except OSError as exc:
                sys.stderr.write(f"[FSRelay] kill result write failed: {exc}\n")


def _is_allowed_tmp_path(path: str) -> bool:
    """True when `path` is absolute and falls under a system temp dir."""
    if not path or not isinstance(path, str):
        return False
    p = Path(path)
    if not p.is_absolute():
        return False
    try:
        resolved = p.resolve()
    except Exception:
        return False
    for allowed in _TMP_ALLOWLIST:
        try:
            resolved.relative_to(allowed)
            return True
        except ValueError:
            continue
    return False


# ── WS Reverse client ─────────────────────────────────────────────

def _ws_connect(url, token, secret, relay_id, root_dir, readonly, allow_exec=False,  # nosec B107
                allow_automation=False, allow_local_screen=False, allow_local=False,
                gateway_cookie="", gateway_key="", session_token="", server_mount="",
                filestore_mount="", skills_mount="", allow_service_tunnels=False):
    """Connect to the PawFlow server via WebSocket and process filesystem commands.

    server_mount: if set, mount a FUSE proxy at this local path that
    forwards each syscall to the server's RelayServerFs handler over
    the same WS tunnel. Read-only in this phase. The path is bind-mounted
    by the operator into any docker container that needs to see the
    user's CLAUDE_SESSIONS_DIR slot.

    filestore_mount: if set, mount a second FUSE proxy at this local
    path that exposes the server FileStore as a virtualized hierarchy
    (/<file_id>/<filename>). Read-only — writes go through the
    HTTP/MCP FileStore APIs, not the FUSE mount.

    skills_mount: if set, mount a third FUSE proxy at this local path
    that exposes the server Agent Skills repository (global + this
    user's skill tree). Read-only — it lets non-CLI providers reach a
    skill's asset files referenced from its instructions.
    """
    _host_helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
    _host_helper_token = os.environ.get("PAWFLOW_HOST_HELPER_TOKEN", "")
    _cp = _build_connection_params(
        url, root_dir, readonly, allow_exec, allow_automation,
        allow_local_screen, allow_local, allow_service_tunnels)
    host, port, path = _cp.host, _cp.port, _cp.path
    use_ssl = _cp.use_ssl
    info = _cp.info

    def _resolve(rel_path):
        if _is_allowed_tmp_path(rel_path):
            return str(Path(rel_path).resolve())
        root = Path(root_dir).resolve()
        target = (root / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        return str(target)

    # Per-connection mutable state (process/session handles). Captured by
    # the action closures below; replaces the old _execute_command.<attr>
    # function-attribute stash.
    _state = RelayWorkerState()

    from pawflow_relay.ws_frame import ws_send as _ws_send_raw, ws_recv as _ws_frame_recv

    def _mark_send_progress():
        _last_activity[0] = time.time()

    def _ws_frame_send(sock_, data, opcode=0x01):
        # An upload in progress is link activity. The watchdog only saw
        # received frames and keepalive pings, and the ping waits for the
        # send lock: while results uploaded back to back on a slow link, the
        # watchdog took the busy link for a dead one and cut it mid-frame.
        _ws_send_raw(sock_, data, opcode, on_progress=_mark_send_progress)

    def _execute_command(msg, on_output=None):
        # Connection-scoped deps are bundled into _dispatch_ctx (built per
        # reconnect, once the socket / send-lock / terminal-manager exist);
        # the per-action routing lives in pawflow_relay._relay_dispatch.
        return _dispatch_execute(_dispatch_ctx, msg, on_output=on_output)

    # ── FUSE mounts (one-shot, survive WS reconnects) ────────────────
    # Create the FUSE mounts BEFORE entering the reconnect loop and
    # tear them down only on final exit. Each WS reconnect swaps the
    # underlying ServerFsClient via SwappableServerFsClient.set_inner;
    # the kernel-side mount and inode allocations stay stable, so
    # bind-mounts of /cc_sessions and /filestore in downstream
    # containers (notably CC) keep working across relay reconnects.
    # Encrypted conversation workspace: before serving any FS op, mount the
    # CryFS cipher-store as the plaintext view at the workspace root. Gated on
    # env the server sets ONLY for an unlocked encrypted workspace; plaintext
    # relays never set these, so this is a no-op for them. The DEK lives in the
    # container's RAM only -- the relay (and its key) vanish when it stops.
    _ws_dek = os.environ.get("PAWFLOW_WS_DEK_B64", "")
    _ws_cipher = os.environ.get("PAWFLOW_WS_CIPHER_DIR", "")
    _ws_mount = os.environ.get("PAWFLOW_WS_MOUNT", "") or root_dir
    if _ws_dek and _ws_cipher:
        try:
            from pawflow_relay import key_ops as _kops
            _wr = _kops.mount_encrypted_workspace(
                {"cipher_dir": _ws_cipher, "mount_dir": _ws_mount, "dek": _ws_dek})
            sys.stderr.write(f"[FSRelay] workspace cryfs mount: {_wr}\n")
        except Exception as _we:
            sys.stderr.write(f"[FSRelay] workspace cryfs mount failed: {_we}\n")

    _server_fs_swap = None
    (_server_fs_swap, _filestore_fs_swap, _skills_fs_swap,
     _server_fs_mount) = _setup_combined_fs(
        server_mount, filestore_mount, skills_mount)

    # Loopback endpoint for scripts that call PawFlow tools (one-shot,
    # survives WS reconnects like the FUSE mounts; see tool_bridge.py).
    from pawflow_relay.tool_bridge import start_tool_bridge
    _tool_bridge = start_tool_bridge()
    _tool_swap = _tool_bridge.swap if _tool_bridge is not None else None

    try:
        from pawflow_relay.remote_mounts import RemoteMountManager
        _remote_mount_mgr = RemoteMountManager()
    except Exception as _rme:
        sys.stderr.write(f"[RemoteFS] manager init failed: {_rme}\n")
        _remote_mount_mgr = None

    reconnect_delay = 1
    while True:
        sock = None
        _disconnect_reason = "connect setup"
        _last_activity = [time.time()]
        if _host_helper:
            try:
                _probe_host_helper(_host_helper, _host_helper_token)
            except (OSError, RuntimeError, ValueError) as exc:
                # Keep this process alive while the WSL/Windows route changes.
                # The bridge resolves the target afresh on every connection,
                # so retrying here recovers without a container restart.
                sys.stderr.write(
                    f"[FSRelay] Host helper unavailable before registration: "
                    f"{exc}; retrying in {reconnect_delay}s\n")
                time.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, 60)
                continue
        try:
            sys.stderr.write(f"[FSRelay] Connecting to {url} ...\n")
            sock = _connect_and_handshake(
                host, port, path, use_ssl, gateway_cookie,
                session_token, gateway_key)

            sys.stderr.write(f"[FSRelay] Connected to {url}\n")

            reg_msg = json.dumps({
                "type": "register",
                "token": token,
                "secret": secret,
                "relay_type": "relay",
                "relay_id": relay_id,
                "info": info,
            }).encode("utf-8")
            _ws_frame_send(sock, reg_msg)

            # The server interposes a fence_snapshot BEFORE the
            # registration ack (B1-O): store the watermarks and
            # acknowledge, so no effect command can ever run under a
            # pre-restart fence. Handshake is single-threaded here.
            _initial_fence_highwaters = {}
            for _handshake_round in range(4):
                opcode, payload = _ws_frame_recv(sock)
                if opcode != 0x01:
                    break
                reg_resp = json.loads(payload.decode("utf-8"))
                if reg_resp.get("type") == "fence_snapshot":
                    for _fk, _fv in (reg_resp.get("highwaters")
                                     or {}).items():
                        try:
                            _initial_fence_highwaters[_fk] = int(_fv)
                        except (TypeError, ValueError):
                            continue
                    _ws_frame_send(sock, json.dumps({
                        "type": "fence_ack",
                        "count": len(_initial_fence_highwaters),
                    }).encode("utf-8"))
                    continue
                if reg_resp.get("type") == "registered":
                    sys.stderr.write(f"[FSRelay] Registered as '{reg_resp.get('relay_id')}'\n")
                break

            reconnect_delay = 1
            _KEEPALIVE_INTERVAL = 30
            _DEAD_TIMEOUT = _env_seconds(
                "PAWFLOW_RELAY_DEAD_TIMEOUT", _DEFAULT_DEAD_TIMEOUT)
            sys.stderr.write(
                f"[FSRelay] Reconnect if the socket is silent for "
                f"{_DEAD_TIMEOUT:g}s (PAWFLOW_RELAY_DEAD_TIMEOUT)\n")
            sock.settimeout(_KEEPALIVE_INTERVAL)
            ws_sock_ref = [sock]  # mutable ref for _execute_command closures
            _last_activity = [time.time()]  # updated on any recv
            import threading as _threading
            from concurrent.futures import ThreadPoolExecutor
            _cmd_workers = _command_pool_workers()
            # No ceiling by default: the relay must never be the reason a
            # command is late. With PAWFLOW_RELAY_COMMAND_WORKERS set, the
            # operator's number is honoured and a wait for a worker is reported.
            _pool = (ThreadPoolExecutor(
                max_workers=_cmd_workers, thread_name_prefix="relay-cmd")
                if _cmd_workers else None)
            sys.stderr.write(
                f"[FSRelay] Command concurrency: "
                f"{_cmd_workers or 'one thread per command'}" 
                f"{' (PAWFLOW_RELAY_COMMAND_WORKERS)' if _cmd_workers else ''}; "
                "interactive actions always run outside it\n")
            _socket_diag = {
                "local_close": "",
                "last_send": "",
                "last_send_error": "",
                "host_helper": "",
            }

            def _diag_summary():
                parts = []
                for key in ("local_close", "last_send", "last_send_error",
                            "host_helper"):
                    value = _socket_diag.get(key) or ""
                    if value:
                        parts.append(f"{key}={value}")
                return ";".join(parts) or "none"

            # Watchdog: interrupt socket I/O if no activity for _DEAD_TIMEOUT.
            # The reconnect owner closes only after all concurrent sends leave
            # the shared send lock.
            _watchdog_stop = _threading.Event()
            def _watchdog():
                while not _watchdog_stop.is_set():
                    _watchdog_stop.wait(15)
                    if _watchdog_stop.is_set():
                        break
                    if _host_helper:
                        try:
                            _probe_host_helper(
                                _host_helper, _host_helper_token, timeout=3)
                            _socket_diag["host_helper"] = ""
                        except (OSError, RuntimeError, ValueError) as exc:
                            _socket_diag["host_helper"] = f"unreachable={exc}"
                            sys.stderr.write(
                                f"[FSRelay] Host helper health check failed: "
                                f"{exc}; keeping relay connection active and "
                                f"retrying the dynamic route\n")
                    idle = time.time() - _last_activity[0]
                    if idle > _DEAD_TIMEOUT:
                        _socket_diag["local_close"] = f"watchdog idle={idle:.0f}s"
                        # Neither a frame received nor a keepalive sent: say
                        # what the loop could have been waiting on, so the
                        # next forced reconnect has a cause, not a guess.
                        sys.stderr.write(
                            f"[FSRelay] Watchdog: no activity for {idle:.0f}s, "
                            f"forcing reconnect (send_lock_held="
                            f"{_send_lock.locked()} diag={_diag_summary()})\n")
                        _shutdown_socket(sock)
                        break
            _wd_thread = _threading.Thread(target=_watchdog, daemon=True, name="relay-watchdog")
            _wd_thread.start()
            _send_lock = _threading.Lock()
            # Child-relay tracking, recreated per connection (mirrors the old
            # per-connection _child_relays = {} reset). cfg is stable across
            # reconnects; the DockerEnv is resolved per spawn below.
            _children = ChildRelayManager()
            _child_cfg = ChildRelayConfig(
                url=url, token=token, secret=secret, readonly=readonly,
                allow_exec=allow_exec, allow_automation=allow_automation,
                allow_local_screen=allow_local_screen, allow_local=allow_local,
                allow_service_tunnels=allow_service_tunnels)

            def _term_send(_frame):
                # PTY reader threads stream output here; take the shared
                # send lock before writing to the (SSL) socket — concurrent
                # writes interleave mid-record and corrupt the stream.
                with _send_lock:
                    _ws_frame_send(sock, _frame)
            # Recreated per (re)connection so PTY sessions never outlive
            # their socket (mirrors the old per-connection _terminal_sessions).
            _term_mgr = TerminalManager(root_dir, _term_send)
            # Connection-scoped dependencies the action dispatcher closes over.
            # Rebuilt per reconnect so it carries the live socket ref / send
            # lock / terminal manager; _state and the flags are stable.
            _dispatch_ctx = DispatchCtx(
                state=_state, term_mgr=_term_mgr, send_lock=_send_lock,
                ws_sock_ref=ws_sock_ref, ws_frame_send=_ws_frame_send,
                resolve=_resolve, forward_to_host_helper=_forward_to_host_helper,
                root_dir=root_dir, readonly=readonly, allow_exec=allow_exec,
                allow_local=allow_local, allow_local_screen=allow_local_screen,
                allow_automation=allow_automation,
                allow_service_tunnels=allow_service_tunnels)
            _disconnect_reason = "unknown"

            # ── Per-WS-connection FUSE clients ──────────────────────────
            # The FUSE mounts themselves were created once before the
            # reconnect loop; here we just build a fresh ServerFsClient
            # bound to THIS sock and swap it into the swappable handle
            # the mount is holding. The kernel-side mount stays live
            # across WS reconnects so downstream container bind-mounts
            # of /cc_sessions and /filestore remain valid.
            _fuse_swaps = (_server_fs_swap, _filestore_fs_swap, _skills_fs_swap)
            _fuse_clients = _attach_fuse_clients(sock, _send_lock, _fuse_swaps)
            _tool_clients = _attach_fuse_clients(sock, _send_lock, (_tool_swap,))

            def _resolve_spawn_docker_env():
                # globals()/args must be read in this (worker) module scope;
                # resolved fresh per spawn so a late-set Docker context is
                # picked up. Mirrors the old inline spawn_relay resolution.
                _parent_docker = globals().get('_DOCKER_EXEC_CONTAINER') or \
                                 getattr(__import__('fs_actions'), '_DOCKER_EXEC_CONTAINER', None) \
                                 if 'fs_actions' in sys.modules else None
                _docker_cpus = getattr(globals().get('args', None), 'docker_cpus', '2')
                _docker_memory = getattr(globals().get('args', None), 'docker_memory', '4g')
                return DockerEnv(parent_docker=bool(_parent_docker),
                                 cpus=_docker_cpus, memory=_docker_memory)

            # The inner recv/dispatch loop lives in ConnSession; bundle the
            # connection-scoped resources and run it until disconnect.
            _session = ConnSession(ConnContext(
                sock=sock, send_lock=_send_lock,
                ws_frame_send=_ws_frame_send, ws_frame_recv=_ws_frame_recv,
                socket_diag=_socket_diag, last_activity=_last_activity,
                pool=_pool, execute_command=_execute_command,
                term_mgr=_term_mgr, children=_children, child_cfg=_child_cfg,
                term_send=_term_send, fuse_clients=_fuse_clients,
                remote_mount_mgr=_remote_mount_mgr,
                resolve_spawn_docker_env=_resolve_spawn_docker_env,
                relay_id=relay_id,
                tool_client=_tool_clients[0]))
            # Watermarks received during the handshake arm the session
            # BEFORE any command can be dispatched.
            _session.fence_highwaters.update(_initial_fence_highwaters)
            # Exposed for the reconnect handler's diagnostic logging below.
            _active_cmd_summary = _session.active_cmd_summary
            # The operator's kill lever stays armed for the whole connection.
            _kill_stop = _threading.Event()
            _threading.Thread(
                target=_watch_operator_kill, args=(_kill_stop,),
                name="relay-operator-kill", daemon=True).start()
            try:
                _disconnect_reason = _session.run()
            finally:
                _kill_stop.set()
                # Each terminal session FIFO parks one thread on get(). The
                # connection is what owns them, so they stop with it instead of
                # surviving into the next reconnect.
                _session.shutdown_term_io()

        except KeyboardInterrupt:
            sys.stderr.write("\n[FSRelay] Shutting down.\n")
            _tm = locals().get('_term_mgr')
            if _tm:
                _tm.close_all()
            # Final exit — unmount the combined FUSE filesystem before
            # returning so we don't leave a dangling pyfuse3 mount
            # pointing at a dead WS.
            if _server_fs_mount is not None:
                try:
                    _server_fs_mount.stop()
                except Exception as _se:
                    sys.stderr.write(f"[FSRelay] combined-fs stop: {_se}\n")
            try:
                _socket_diag["local_close"] = "keyboard_interrupt"
                _shutdown_socket(sock)
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            return
        except Exception as e:
            _idle = 0.0
            try:
                _idle = time.time() - _last_activity[0]
            except Exception:
                logging.getLogger(__name__).debug(
                    "Failed to compute relay idle time", exc_info=True)
            sys.stderr.write(
                f"[FSRelay] Connection error: {type(e).__name__}: {e} "
                f"(last_activity={_idle:.1f}s "
                f"reason={locals().get('_disconnect_reason', 'exception')} "
                f"inflight={locals().get('_active_cmd_summary', lambda: 'unknown')()} "
                f"diag={locals().get('_diag_summary', lambda: 'unknown')()})\n")
        finally:
            try:
                from pawflow_relay.website_browser import cleanup_sessions
                cleanup_sessions(_state)
            except Exception:
                logging.getLogger(__name__).debug(
                    "Website browser session cleanup failed", exc_info=True)
            # Guard: on early connect errors, _term_mgr may not be defined
            # yet (it is created during per-connection setup, past the
            # handshake).
            _tm = locals().get('_term_mgr')
            if _tm:
                _tm.close_all()
            # Detach the per-WS ServerFsClient from the FUSE mount and
            # cancel its pending requests with EIO so the kernel doesn't
            # hang on the dead socket. The FUSE mount itself stays up
            # across reconnects — see the one-shot setup before this loop.
            # _fuse_clients may be undefined on an early connect error;
            # detach still clears the swaps (which are always defined).
            _detach_fuse_clients(
                (_server_fs_swap, _filestore_fs_swap, _skills_fs_swap),
                locals().get('_fuse_clients'))
            _detach_fuse_clients(
                (_tool_swap,), locals().get('_tool_clients'))
            # Stop watchdog
            try:
                _watchdog_stop.set()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            # Interrupt recv/write without releasing the descriptor. A worker
            # may still be inside SSL_write and must leave the send lock before
            # this connection owner closes the socket.
            try:
                _shutdown_socket(sock)
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            _cmd_pool = locals().get('_pool')
            if _cmd_pool is not None:
                try:
                    _cmd_pool.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            # Always close before reconnecting, serialized with every writer.
            try:
                _close_lock = locals().get('_send_lock')
                if _close_lock is None:
                    if sock is not None:
                        sock.close()
                else:
                    with _close_lock:
                        if sock is not None:
                            sock.close()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

        sys.stderr.write(f"[FSRelay] Reconnecting in {reconnect_delay}s ...\n")
        time.sleep(reconnect_delay)
        # Exponential backoff: 1s → 2s → 4s → 8s → 16s → 30s → 60s
        reconnect_delay = min(reconnect_delay * 2, 60)
