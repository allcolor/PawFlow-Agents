"""RelayThread host helper socket + local desktop/terminal/code-server."""

import logging

import json
import hmac
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

from pawflow_relay.utils import (
    find_free_port,
)
# The host helper's local protocol is JSON lines; bytes (file contents,
# screenshots) cross it as base64 references, decoded back on the other side.
from pawflow_relay.binary_channel import json_line_dumps, json_line_loads

# Split out of pawflow_relay/thread.py for the <=800-line rule; composed back
# into RelayThread (invariant 2: MRO/shared state). Whole pkg is vendored via copytree.

from pawflow_relay._thread_base import _host_abs_path, _host_python_command, _relay_tools_dir  # noqa: F401,E402


class _RelayHostHelperMixin:
    """host helper socket + local desktop/terminal/code-server."""

    def _run_host_helper(self, port: int):
        """TCP server on the host for commands that must run outside Docker."""
        srv = None
        stop_event = getattr(self, "_host_helper_stop_event", self._stop_event)
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("0.0.0.0", port))  # nosec B104 - relay container must connect.
            srv.listen(5)
            srv.settimeout(2)
            self._log(f"[Relay] Host helper listening on port {port}")
        except OSError as exc:
            self._host_helper_error = exc
            self._log(f"[Relay] Host helper failed to listen on port {port}: {exc}")
            if srv is not None:
                srv.close()
            return
        finally:
            ready = getattr(self, "_host_helper_ready", None)
            if ready is not None:
                ready.set()

        try:
            while not self._stop_event.is_set() and not stop_event.is_set():
                try:
                    conn, _addr = srv.accept()
                except socket.timeout:
                    continue
                except (ConnectionAbortedError, ConnectionResetError) as exc:
                    if self._stop_event.is_set():
                        break
                    self._log(
                        f"[Relay] Host helper transient accept failure: {exc}; "
                        "continuing")
                    continue
                except OSError as exc:
                    if self._stop_event.is_set():
                        break
                    self._host_helper_error = exc
                    self._log(
                        f"[Relay] Host helper accept failed: {exc}; stopping")
                    break
                # Handle each connection in its own thread (terminal sessions are persistent)
                connections = getattr(self, "_host_helper_connections", None)
                if connections is not None:
                    connections.add(conn)
                threading.Thread(
                    target=self._handle_host_helper_conn_safe, args=(conn,),
                    daemon=True, name="host-helper-conn").start()
        finally:
            srv.close()

    def _handle_host_helper_conn_safe(self, conn):
        """Wrapper that closes conn unless the handler takes ownership."""
        _close_conn = True
        try:
            _close_conn = self._handle_host_helper_conn(conn)
        except Exception as e:
            self._log(f"[Relay] Host helper error: {e}")
        finally:
            connections = getattr(self, "_host_helper_connections", None)
            if connections is not None:
                connections.discard(conn)
            if _close_conn is not False:
                try:
                    conn.close()
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

    def _handle_host_helper_conn(self, conn):
        """Handle a single host helper connection."""
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk

        req = json_line_loads(buf.split(b"\n")[0])
        action = req.get("action", "")
        expected = str(getattr(self, "_host_helper_token", "") or "")
        supplied = str(req.pop("_host_helper_token", "") or "")
        if not expected or not hmac.compare_digest(expected, supplied):
            resp = json.dumps({
                "type": "error", "error": "Invalid host helper capability",
            }) + "\n"
            conn.sendall(resp.encode("utf-8"))
            return

        if action == "host_helper_ping":
            resp = json.dumps({
                "type": "result", "data": {"ok": True},
            }) + "\n"
            conn.sendall(resp.encode("utf-8"))
            return

        if action.startswith("service_tunnel_"):
            permitted = self.allow_service_tunnels
            denial = "Service tunnels are disabled on this relay; requires allow_service_tunnels"
        elif action in ("local_desktop_connect", "start_local_desktop",
                        "stop_local_desktop", "local_screen_check") or action.startswith("screen_"):
            permitted = self.allow_remote_desktop
            denial = "Remote desktop is disabled; requires allow_remote_desktop"
        elif action in ("open_local_terminal", "write_terminal", "resize_terminal",
                        "close_terminal", "start_local_code_server", "exec", "exec_stream",
                        "claude_auth_login", "codex_auth_login", "gemini_auth_login",
                        "cli_runtime"):
            permitted = self.allow_local and self.allow_exec
            denial = "Host action requires allow_local and allow_exec"
        else:
            permitted = self.allow_local
            denial = "Host action requires allow_local"
        if not permitted:
            conn.sendall((json.dumps({
                "type": "error", "error": denial,
            }) + "\n").encode("utf-8"))
            return

        if action == "local_desktop_connect":
            self._host_desktop_connect(conn, req)
            return

        if action == "egress_connect":
            self._host_egress_connect(conn, req)
            return

        tools_dir = _relay_tools_dir()
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)

        if action.startswith("service_tunnel_"):
            from pawflow_relay.service_tunnels import handle_action
            try:
                result = handle_action(action, req)
                resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            except Exception as exc:
                resp = json.dumps({"type": "error", "error": str(exc)}) + "\n"
            conn.sendall(resp.encode("utf-8"))

        elif action == "cli_runtime":
            # Docker commands of PawFlow's relay-hosted CLI containers, checked
            # here again (pawflow_relay._host_cli_runtime).
            from pawflow_relay._host_cli_runtime import run_cli_runtime
            try:
                result = run_cli_runtime(
                    req, mount_roots=(os.path.abspath(self.directory),))
                resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            except Exception as exc:
                self._log(f"[HostHelper] cli_runtime refused: {exc}")
                resp = json.dumps({"type": "error", "error": str(exc)}) + "\n"
            conn.sendall(resp.encode("utf-8"))

        elif action in ("claude_auth_login", "codex_auth_login", "gemini_auth_login"):
            from pawflow_relay.auth import (
                claude_auth_login as _claude_auth_login,
                codex_auth_login as _codex_auth_login,
                gemini_auth_login as _gemini_auth_login,
            )
            _login_fn = {
                "claude_auth_login": _claude_auth_login,
                "codex_auth_login": _codex_auth_login,
                "gemini_auth_login": _gemini_auth_login,
            }[action]

            def _send_progress(data):
                try:
                    msg = json.dumps({"type": "progress", "data": data}) + "\n"
                    conn.sendall(msg.encode("utf-8"))
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

            result = _login_fn(req, send_progress=_send_progress)
            resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            conn.sendall(resp.encode("utf-8"))

        elif action in ("start_local_desktop", "stop_local_desktop",
                        "local_screen_check") or action.startswith("screen_"):
            self._handle_host_screen_action(conn, req, action)

        elif action == "open_local_terminal":
            # Open PTY, send result, then stream terminal_data as progress
            # The relay's _forward_to_host_helper will forward progress to the server WS
            self._host_terminal_persistent(conn, req)
            return False  # conn managed by _host_terminal_persistent, don't close

        elif action in ("write_terminal", "resize_terminal", "close_terminal"):
            sid = req.get("session_id", "")
            if hasattr(self, '_local_terminals') and sid in self._local_terminals:
                t = self._local_terminals[sid]
                if action == "write_terminal":
                    import base64 as _b64w
                    raw = _b64w.b64decode(req.get("data", ""))
                    t["write"](raw)
                elif action == "resize_terminal":
                    t["resize"](req.get("cols", 80), req.get("rows", 24))
                elif action == "close_terminal":
                    t["kill"]()
                    self._local_terminals.pop(sid, None)
                resp = json.dumps({"type": "result", "data": {"ok": True}}) + "\n"
                conn.sendall(resp.encode("utf-8"))
            else:
                resp = json.dumps({"type": "error", "error": f"Terminal session {sid} not found"}) + "\n"
                conn.sendall(resp.encode("utf-8"))

        elif action == "start_local_code_server":
            result = self._host_start_local_code_server(req)
            resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            conn.sendall(resp.encode("utf-8"))

        elif action == "http_fetch":
            # Run the fetch on the host (where 'localhost' = real localhost).
            # Stream chunks back as http_response events; the relay forwards
            # them to PawFlow via WebSocket.
            from fs_http import action_http_fetch as _http_fetch
            _chunk_stats = {"bytes": 0, "chunks": 0, "status": None}

            def _on_chunk(kind, data):
                if kind == "start":
                    _chunk_stats["status"] = data.get("status") if isinstance(data, dict) else None
                elif kind == "chunk":
                    _chunk_stats["bytes"] += len(data or b"")
                    _chunk_stats["chunks"] += 1
                    # This local line protocol is JSON: bytes travel as
                    # base64 to the relay, which sends them on raw.
                    import base64 as _b64
                    data = _b64.b64encode(data or b"").decode("ascii")
                try:
                    msg = json.dumps({"type": "http_response", "kind": kind,
                                       "data": data}) + "\n"
                    conn.sendall(msg.encode("utf-8"))
                except Exception as _se:
                    self._log(
                        f"[HostHelper] http_fetch sendall({kind}) failed: {_se}")
            try:
                result = _http_fetch(".", ".", req, on_chunk=_on_chunk)
                # Only log abnormal outcomes: error statuses, zero-
                # byte responses, or failed results. Happy path (200
                # + bytes) stays quiet.
                _ok = result.get("ok") if isinstance(result, dict) else False
                _status = _chunk_stats["status"]
                if (not _ok or (_status and _status >= 400)
                        or _chunk_stats["bytes"] == 0):
                    self._log(
                        f"[HostHelper] http_fetch status={_status} "
                        f"bytes={_chunk_stats['bytes']} "
                        f"chunks={_chunk_stats['chunks']} ok={_ok}")
                resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            except Exception as e:
                self._log(f"[HostHelper] http_fetch EXCEPTION: {e}")
                resp = json.dumps({"type": "error", "error": str(e)}) + "\n"
            conn.sendall(resp.encode("utf-8"))

        else:
            try:
                if not self.allow_local:
                    raise PermissionError(
                        "Local execution disabled. Start relay with --allow-local")
                from fs_actions import ACTIONS as _FS_ACTIONS
                handler = _FS_ACTIONS.get(action)
                if not handler:
                    raise ValueError(f"Unknown action: {action}")

                abs_path = _host_abs_path(req.get("path", "."), self.directory)
                if action in ("exec", "exec_stream"):
                    result = self._host_exec_with_tools(conn, handler, abs_path, req)
                else:
                    result = handler(self.directory, abs_path, req)
                resp = json_line_dumps({"type": "result", "data": result}) + "\n"
            except Exception as e:
                resp = json.dumps({"type": "error", "error": str(e)}) + "\n"
            conn.sendall(resp.encode("utf-8"))

    def _host_exec_with_tools(self, conn, handler, abs_path, req):
        """Run a local=true command; give it PawFlow tools if it has a capability.

        The command's tool calls travel back to the worker on this same
        connection (``tool_request`` / ``tool_response`` lines), so they reach
        the server over the worker's authenticated WebSocket.
        """
        from pawflow_relay.tool_bridge import LineTunnel, exec_bridge
        env = req.get("env") if isinstance(req.get("env"), dict) else None
        tunnel = LineTunnel(conn)
        with exec_bridge(env, tunnel.request) as bridge:
            if bridge is not None:
                threading.Thread(
                    target=tunnel.reader, name="host-tool-tunnel",
                    daemon=True).start()
            return handler(self.directory, abs_path, req, allow_exec=self.allow_exec)

    def _host_desktop_connect(self, conn, req):
        """Tunnel only the current host desktop's WebSocket listener."""
        import select

        upstream = None
        try:
            with self._host_desktop_lifecycle_lock:
                if not self.allow_remote_desktop:
                    raise PermissionError("Remote desktop is disabled")
                procs = getattr(self, "_local_desktop_procs", None)
                if not procs or any(proc.poll() is not None for proc in procs):
                    raise ValueError("Host desktop is not running")
                port = int(req.get("port") or 0)
                allowed = {getattr(self, "_local_desktop_novnc_port", 0),
                           getattr(self, "_local_desktop_voxl_port", 0)}
                if not port or port not in allowed:
                    raise ValueError(
                        "Desktop port does not match the running host desktop")
                upstream = socket.create_connection(("127.0.0.1", port), timeout=10)
        except (OSError, ValueError) as exc:
            conn.sendall((json.dumps({
                "type": "error", "error": str(exc),
            }) + "\n").encode("utf-8"))
            return

        try:
            conn.sendall(b'{"type":"result","data":{"ok":true}}\n')
            sockets = (conn, upstream)
            while not self._stop_event.is_set():
                readable, _, exceptional = select.select(sockets, (), sockets, 1)
                if exceptional:
                    break
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    destination = upstream if source is conn else conn
                    destination.sendall(data)
        except OSError:
            logging.getLogger(__name__).debug("Host desktop tunnel closed", exc_info=True)
        finally:
            upstream.close()

    def _host_egress_connect(self, conn, req):
        """Open an LLM egress TCP connection from the host, then pipe bytes.

        Only public destinations (pawflow_relay._relay_egress): the tunnel
        reaches internet APIs from the user's machine, never its LAN.
        """
        import select
        from pawflow_relay._relay_egress import connect_public

        try:
            upstream = connect_public(req.get("host"), req.get("port"))
        except Exception as exc:
            conn.sendall((json.dumps({
                "type": "error", "error": str(exc),
            }) + "\n").encode("utf-8"))
            return
        try:
            conn.sendall(b'{"type":"result","data":{"ok":true}}\n')
            sockets = (conn, upstream)
            while not self._stop_event.is_set():
                readable, _, exceptional = select.select(sockets, (), sockets, 1)
                if exceptional:
                    break
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    destination = upstream if source is conn else conn
                    destination.sendall(data)
        except OSError:
            logging.getLogger(__name__).debug("Host egress tunnel closed", exc_info=True)
        finally:
            upstream.close()

    def _handle_host_screen_action(self, conn, req, action):
        """Handle screen/desktop actions on the host machine."""
        try:
            if action == "start_local_desktop":
                result = self._host_start_local_desktop(req)
            elif action == "stop_local_desktop":
                result = self._host_stop_local_desktop(req)
            elif action.startswith("screen_"):
                result = self._host_screen_tool(req, action)
            else:
                result = {"error": f"Unsupported host action: {action}"}

            if "error" in result:
                resp = json.dumps({"type": "error", "error": result["error"]}) + "\n"
            else:
                resp = json_line_dumps({"type": "result", "data": result}) + "\n"
        except Exception as e:
            resp = json.dumps({"type": "error", "error": str(e)}) + "\n"

        conn.sendall(resp.encode("utf-8"))

    def _host_start_local_desktop(self, req):
        """Start or reuse the host Desktop as one atomic lifecycle command."""
        with self._host_desktop_lifecycle_lock:
            return self._host_start_local_desktop_locked(req)

    def _host_start_local_desktop_locked(self, req):
        """Start VNC + websockify on the host to share the local screen."""
        import subprocess as _sp  # nosec B404

        if hasattr(self, '_local_desktop_procs') and self._local_desktop_procs:
            alive = all(p.poll() is None for p in self._local_desktop_procs)
            if alive:
                return {"novnc_port": self._local_desktop_novnc_port,
                        "voxl_port": getattr(self, "_local_desktop_voxl_port", 0) or 0,
                        "voxl_password": getattr(self, "_local_desktop_voxl_password", ""),
                        "session_id": getattr(self, '_local_desktop_session_id', None),
                        "started_at": getattr(self, '_local_desktop_started_at', None),
                        "already_running": True}
            for p in self._local_desktop_procs:
                try:
                    p.kill()
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            self._local_desktop_procs = None

        _platform = sys.platform
        vnc_port = 0
        novnc_port = int(req.get("novnc_port", 0))

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("", 0))
            vnc_port = s.getsockname()[1]
        if not novnc_port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("", 0))
                novnc_port = s.getsockname()[1]

        procs = []

        # voxl first: it streams the real screen on Linux (X11), Windows and
        # macOS by itself. VNC + websockify below is the fallback viewer, and
        # a missing VNC piece is fatal only when voxl is not running either.
        from pawflow_relay.voxl import start_voxl
        voxl = None
        if _platform in ("win32", "darwin") or os.environ.get("DISPLAY"):
            voxl = start_voxl(addr="127.0.0.1")
        if voxl:
            procs.append(voxl[0])

        def _vnc_unavailable(error):
            if not voxl:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                return {"error": error}
            self._log(f"[Relay] Local noVNC fallback unavailable: {error}")
            return self._host_local_desktop_started(procs, 0, 0, voxl)

        websockify_cmd = shutil.which("websockify")
        if websockify_cmd:
            _ws_base = [websockify_cmd]
        else:
            _python_cmd = _host_python_command()
            if not _python_cmd:
                return _vnc_unavailable("websockify not installed. Install with: pip install websockify")
            try:
                _sp.run([_python_cmd, "-m", "websockify", "--help"],  # nosec B603
                        capture_output=True, timeout=5)
                _ws_base = [_python_cmd, "-m", "websockify"]
            except Exception:
                return _vnc_unavailable("websockify not installed. Install with: pip install websockify")

        if _platform == "win32":
            _existing = False
            for _tp in [5900, 5901]:
                try:
                    _ts = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    _ts.settimeout(1)
                    _ts.connect(("localhost", _tp))
                    _ts.close()
                    vnc_port = _tp
                    _existing = True
                    break
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            if not _existing:
                winvnc = None
                for candidate in [
                    r"C:\Program Files\TightVNC\tvnserver.exe",
                    r"C:\Program Files\uvnc bvba\UltraVNC\winvnc.exe",
                    r"C:\Program Files (x86)\TightVNC\tvnserver.exe",
                ]:
                    if os.path.exists(candidate):
                        winvnc = candidate
                        break
                if not winvnc:
                    winvnc = shutil.which("tvnserver") or shutil.which("winvnc")
                if not winvnc:
                    return _vnc_unavailable("No VNC server found. Install TightVNC or UltraVNC.")
                p_vnc = _sp.Popen([winvnc, "-rfbport", str(vnc_port), "-localhost"],  # nosec B603
                                  stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
                procs.append(p_vnc)

        elif _platform == "linux":
            display = os.environ.get("DISPLAY", ":0")
            if not shutil.which("x11vnc"):
                return _vnc_unavailable("x11vnc not installed")
            p_vnc = _sp.Popen(  # nosec B603, B607
                ["x11vnc", "-display", display, "-forever", "-nopw",
                 "-rfbport", str(vnc_port), "-shared", "-noxdamage"],
                stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
            procs.append(p_vnc)

        elif _platform == "darwin":
            vnc_port = 5900
        else:
            return _vnc_unavailable(f"Unsupported platform: {_platform}")

        time.sleep(0.5)

        _ws_cmd = _ws_base + [str(novnc_port), f"localhost:{vnc_port}"]
        p_ws = _sp.Popen(_ws_cmd, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)  # nosec B603
        procs.append(p_ws)
        return self._host_local_desktop_started(procs, vnc_port, novnc_port, voxl)

    def _host_local_desktop_started(self, procs, vnc_port, novnc_port, voxl):
        """Record a started host desktop and answer the relay."""
        self._local_desktop_procs = procs
        self._local_desktop_vnc_port = vnc_port
        self._local_desktop_novnc_port = novnc_port
        _proc, voxl_port, voxl_password = voxl or (None, 0, "")
        self._local_desktop_voxl_port = voxl_port
        self._local_desktop_voxl_password = voxl_password
        import uuid as _uuid
        self._local_desktop_session_id = _uuid.uuid4().hex
        self._local_desktop_started_at = time.time()

        return {"vnc_port": vnc_port, "novnc_port": novnc_port,
                "voxl_port": voxl_port, "voxl_password": voxl_password,
                "session_id": self._local_desktop_session_id,
                "started_at": self._local_desktop_started_at,
                "local_screen": True}

    def _host_stop_local_desktop(self, req=None):
        """Compare and stop the host Desktop under the lifecycle lock."""
        with self._host_desktop_lifecycle_lock:
            return self._host_stop_local_desktop_locked(req)

    def _host_stop_local_desktop_locked(self, req=None):
        # Compare-and-stop mirroring the relay contract: a stale
        # session_id must never stop a newer host desktop session.
        _wanted = (req or {}).get("session_id", "")
        _current = getattr(self, '_local_desktop_session_id', None)
        if (_wanted and getattr(self, '_local_desktop_procs', None)
                and _wanted != _current):
            return {"stopped": False, "conflict": True,
                    "current_session_id": _current}
        if hasattr(self, '_local_desktop_procs') and self._local_desktop_procs:
            for p in self._local_desktop_procs:
                if p.poll() is None:
                    p.terminate()
            for p in self._local_desktop_procs:
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
            self._local_desktop_procs = None
            self._local_desktop_voxl_port = 0
            self._local_desktop_voxl_password = ""  # nosec B105 - cleared on stop, not a secret
            self._local_desktop_session_id = None
            self._local_desktop_started_at = None
            self._log("[Relay] Local desktop stopped")
            return {"ok": True}
        return {"was_running": False}

    def _host_screen_tool(self, req, action):
        """Forward screen automation actions to the host's screen tools."""
        tools_dir = _relay_tools_dir()
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from screen_actions import handle_screen_action
        return handle_screen_action(action, req)

    def _host_terminal_persistent(self, conn, req):
        """Open a PTY on the host, stream terminal_data as progress on the TCP conn.

        Same mechanism as the Docker relay terminal — the PTY reader sends
        terminal_data messages, and write_terminal/resize_terminal come as
        separate host helper calls on new TCP connections.

        The relay's _forward_to_host_helper forwards progress messages
        to the server WS, where dispatch_terminal_data sends them to
        the browser — exactly like the Docker terminal path.
        """
        import subprocess as _sp  # nosec B404
        import shutil
        import uuid as _uuid
        import base64

        cols = req.get("cols", 80)
        rows = req.get("rows", 24)
        shell = req.get("shell")

        if not shell:
            if sys.platform == "win32":
                shell = (shutil.which("pwsh")
                         or shutil.which("powershell")
                         or shutil.which("git-bash")
                         or shutil.which("bash")
                         or "cmd.exe")
            else:
                shell = os.environ.get("SHELL", "/bin/bash")

        session_id = f"local_term_{_uuid.uuid4().hex[:8]}"
        # Default: an interactive shell. A relay-hosted CLI container's
        # terminal attaches to its tmux instead (validated, nothing else).
        command = [shell]
        if req.get("argv") is not None:
            from pawflow_relay._relay_runtime_tunnel import validate_attach_argv
            command = validate_attach_argv(req.get("argv"))

        # Same environment as a `bash` tool call on this host: the process
        # environment plus the server-resolved variables and secrets.
        env = os.environ.copy()
        if isinstance(req.get("env"), dict):
            env.update(req["env"])

        try:
            if sys.platform != "win32":
                import pty as _pty_mod
                import fcntl
                import struct
                import termios
                master, slave = _pty_mod.openpty()
                winsize = struct.pack("HHHH", rows, cols, 0, 0)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)
                env["TERM"] = "xterm-256color"
                proc = _sp.Popen(  # nosec B603
                    command, stdin=slave, stdout=slave, stderr=slave,
                    cwd=self.directory, preexec_fn=os.setsid,
                    close_fds=True, env=env)
                os.close(slave)

                def _read():
                    return os.read(master, 4096)

                def _write(data):
                    os.write(master, data)

                def _resize(c, r):
                    ws = struct.pack("HHHH", r, c, 0, 0)
                    fcntl.ioctl(master, termios.TIOCSWINSZ, ws)

                def _kill():
                    proc.kill()
            else:
                try:
                    from winpty import PtyProcess
                except (ImportError, OSError) as exc:
                    # Older Relay Desktop artifacts omitted pywinpty. Keep
                    # host-local terminals usable until the client is updated.
                    self._log(
                        "[Relay] winpty unavailable; using redirected "
                        f"terminal process: {exc}")
                    proc = _sp.Popen(  # nosec B603
                        command, stdin=_sp.PIPE, stdout=_sp.PIPE,
                        stderr=_sp.STDOUT, cwd=self.directory, bufsize=0,
                        env=env,
                        creationflags=getattr(
                            _sp, "CREATE_NEW_PROCESS_GROUP", 0))

                    def _read():
                        data = proc.stdout.read(4096)
                        if not data:
                            raise EOFError
                        return data

                    def _write(data):
                        payload = (data if isinstance(data, bytes)
                                   else data.encode("utf-8"))
                        proc.stdin.write(payload)
                        proc.stdin.flush()

                    def _resize(c, r):
                        return None

                    def _kill():
                        proc.kill()
                else:
                    pty_proc = PtyProcess.spawn(
                        command, cwd=self.directory,
                        dimensions=(rows, cols), env=env)

                    def _read():
                        pty_proc.fileobj.settimeout(0.1)
                        try:
                            data = pty_proc.fileobj.recv(4096)
                            if not data:
                                raise EOFError
                            return data
                        except socket.timeout:
                            return b""
                        except OSError:
                            raise EOFError

                    def _write(data):
                        pty_proc.write(
                            data.decode("utf-8", errors="replace")
                            if isinstance(data, bytes) else data)

                    def _resize(c, r):
                        pty_proc.setwinsize(r, c)

                    def _kill():
                        try:
                            import signal as _sig
                            pty_proc.kill(_sig.SIGTERM)
                        except Exception:
                            logging.getLogger(__name__).debug(
                                "Ignored exception", exc_info=True)

            # Store session for write/resize/close from separate TCP calls
            if not hasattr(self, '_local_terminals'):
                self._local_terminals = {}
            self._local_terminals[session_id] = {
                "write": _write, "resize": _resize, "kill": _kill,
            }

            # Send result immediately
            result_msg = json.dumps({
                "type": "result",
                "data": {"session_id": session_id},
            }) + "\n"
            conn.sendall(result_msg.encode("utf-8"))

            # Stream terminal_data as progress messages on this TCP connection.
            # The relay's _forward_to_host_helper reads these and forwards
            # them to the server WS → dispatch_terminal_data → browser.
            self._log(f"[Relay] Local terminal {session_id} opened ({shell})")
            try:
                while True:
                    try:
                        data = _read()
                    except EOFError:
                        break
                    if not data:
                        continue
                    progress = json.dumps({
                        "type": "progress",
                        "data": {
                            "type": "terminal_data",
                            "session_id": session_id,
                            "data": base64.b64encode(data).decode("ascii"),
                        },
                    }) + "\n"
                    try:
                        conn.sendall(progress.encode("utf-8"))
                    except (BrokenPipeError, OSError):
                        break
            finally:
                _kill()
                self._local_terminals.pop(session_id, None)
                # Send terminal_exit
                try:
                    exit_msg = json.dumps({
                        "type": "progress",
                        "data": {
                            "type": "terminal_exit",
                            "session_id": session_id,
                        },
                    }) + "\n"
                    conn.sendall(exit_msg.encode("utf-8"))
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
                try:
                    conn.close()
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
                self._log(f"[Relay] Local terminal {session_id} closed")

        except Exception as e:
            resp = json.dumps({"type": "error", "error": f"Failed: {e}"}) + "\n"
            try:
                conn.sendall(resp.encode("utf-8"))
                conn.close()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

    def _host_start_local_code_server(self, req):
        """Start code-server on the host machine."""
        import subprocess as _sp  # nosec B404
        import http.client
        import shutil

        code_server = shutil.which("code-server")
        if not code_server:
            return {"error": "code-server not installed on host. Install with: npm install -g code-server"}

        port = find_free_port()
        base_path = req.get("base_path", "")
        abs_proxy_base_path = base_path.rstrip("/")
        if hasattr(self, '_local_code_server'):
            for old_port, old_proc in list(self._local_code_server.items()):
                if old_proc.poll() is None:
                    old_base = getattr(self, '_local_code_server_base_path', {}).get(old_port, "")
                    if old_base != base_path:
                        old_proc.terminate()
                        self._local_code_server.pop(old_port, None)
        args = [
            code_server,
            "--port", str(port),
            "--auth", "none",
            "--disable-telemetry",
            "--disable-workspace-trust",
            "--abs-proxy-base-path", abs_proxy_base_path,
            "--bind-addr", f"127.0.0.1:{port}",
            str(Path(self.directory).resolve()),
        ]
        try:
            proc = _sp.Popen(  # nosec B603
                args,
                stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
            ready_path = "/"
            deadline = time.time() + 10
            ready = False
            last_err = ""
            while time.time() < deadline:
                rc = proc.poll()
                if rc is not None:
                    return {"error": f"code-server exited with status {rc}"}
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
                    conn.request("GET", ready_path)
                    resp = conn.getresponse()
                    resp.read(1024)
                    conn.close()
                    if resp.status < 500:
                        ready = True
                        break
                except Exception as e:
                    last_err = str(e)
                time.sleep(0.2)
            if not ready:
                try:
                    proc.terminate()
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
                return {"error": f"code-server did not become ready on port {port}: {last_err}"}
            if not hasattr(self, '_local_code_server'):
                self._local_code_server = {}
            self._local_code_server[port] = proc
            if not hasattr(self, '_local_code_server_base_path'):
                self._local_code_server_base_path = {}
            self._local_code_server_base_path[port] = base_path
            return {"port": port, "upstream_base_path": "/"}
        except Exception as e:
            return {"error": f"Failed to start code-server: {e}"}
