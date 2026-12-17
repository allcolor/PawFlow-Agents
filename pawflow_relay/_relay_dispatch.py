"""Per-message action dispatcher for the relay worker.

The ordered gates (readonly check, key-ops opt-in, local-forward, path
resolution, the host-auth logins, the explicitly-local forward, and the
fs_actions fallback) stay imperative because their RELATIVE ORDER carries
meaning. The order-independent "pure" actions (terminal, code-server, desktop
VNC + their WS tunnels, script sync) are routed through the _DISPATCH table.

This is order-preserving: none of the table actions are in the
``_EXPLICITLY_LOCAL`` set nor start with ``screen_``, so consulting the table
right after path resolution (before the explicitly-local forward block) is
equivalent to their previous positions in the if/elif chain. The local=True
forward at the top already returns for every local-flagged message, so the
table is only ever reached for non-local actions.

Connection-scoped dependencies (process/session state, the terminal manager,
send lock, live socket ref, path resolver, host-forward helper, --allow-*
flags) are carried in a DispatchCtx and read directly as ``ctx.<field>``.
"""
import json
import logging
import os
from dataclasses import dataclass

from pawflow_relay.auth import (
    claude_auth_login as _claude_auth_login,
    codex_auth_login as _codex_auth_login,
    gemini_auth_login as _gemini_auth_login,
)
from pawflow_relay._relay_codeserver import (
    start_code_server as _cs_start,
    stop_code_server as _cs_stop,
    cs_ws_open as _cs_ws_open,
    cs_ws_send as _cs_ws_send,
    cs_ws_close as _cs_ws_close,
)
from pawflow_relay._relay_desktop import (
    novnc_asset as _dt_novnc_asset,
    desktop_ws_open as _dt_ws_open,
    desktop_ws_send as _dt_ws_send,
    desktop_ws_close as _dt_ws_close,
    audio_stream_open as _dt_audio_open,
    audio_stream_close as _dt_audio_close,
    start_desktop as _dt_start_desktop,
    stop_desktop as _dt_stop_desktop,
    desktop_status as _dt_desktop_status,
    start_local_desktop as _dt_start_local_desktop,
    stop_local_desktop as _dt_stop_local_desktop,
    local_screen_check as _dt_local_screen_check,
)
from pawflow_relay._relay_actions import (
    http_proxy as _act_http_proxy,
    script_hash as _act_script_hash,
    update_scripts as _act_update_scripts,
)
from pawflow_relay._relay_egress import (
    egress_open as _eg_open,
    egress_send as _eg_send,
    egress_close as _eg_close,
)
from pawflow_relay._relay_runtime_tunnel import (
    runtime_listen as _rt_listen,
    runtime_send as _rt_send,
    runtime_close as _rt_close,
)
from pawflow_relay import service_tunnels as _service_tunnels
from pawflow_relay import scratchdir as _scratchdir
from pawflow_relay import website_browser as _website_browser

# Actions refused in readonly mode (mirrors the relay HTTP write set).
_WRITE_ACTIONS = frozenset({
    "write_file", "write_file_chunked", "copy_file", "delete_file", "mkdir",
    "atomic_write_file", "append_file", "truncate_file", "http_fetch_to_file",
    "extract_zip_subtree",
    "website_browser_start", "browser_console_extract", "website_browser_stop",
    "find_replace", "edit", "batch_edit", "apply_patch", "edit_notebook",
    "exec", "exec_stream",
    "scratchdir_ensure", "scratchdir_renew", "scratchdir_clear",
})

# Host-level actions forwarded to the host helper when running in Docker.
_EXPLICITLY_LOCAL = (
    "start_local_desktop", "stop_local_desktop", "local_screen_check",
    "open_local_terminal", "start_local_code_server")

_EXEC_DENIED = {"ok": False, "error": "Exec not allowed"}


@dataclass
class DispatchCtx:
    """Connection-scoped dependencies for execute_command."""
    state: object
    term_mgr: object
    send_lock: object
    ws_sock_ref: object
    ws_frame_send: object
    resolve: object
    forward_to_host_helper: object
    root_dir: str
    readonly: bool
    allow_exec: bool
    allow_local: bool
    allow_local_screen: bool
    allow_automation: bool
    allow_service_tunnels: bool = False


def _forward(ctx, msg):
    """Forward a message to the host helper over the live socket."""
    _host_helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
    return ctx.forward_to_host_helper(
        _host_helper, dict(msg), ctx.ws_sock_ref[0], _locked_send(ctx))


def _locked_send(ctx):
    """Relay socket sender that holds the send lock for each frame.

    The host-helper forward streams progress and HTTP frames while other
    threads write results on the same socket; unlocked SSL writes interleave
    mid-record and break the link.
    """
    def _send(sock, frame, opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(sock, frame, opcode)
    return _send


def _fwd_local_term(ctx, msg):
    """Forward a local_term_* terminal op to the host helper, or None.

    Returns the forward result when a host helper is configured (the terminal
    lives on the user's host), else None so the caller falls through to the
    in-relay terminal manager.
    """
    if os.environ.get("PAWFLOW_HOST_HELPER", ""):
        return _forward(ctx, msg)
    return None


# ── Pure action handlers (order-independent; routed via _DISPATCH) ──

def _h_open_terminal(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED
    try:
        _sid = ctx.term_mgr.open(
            cols=msg.get("cols", 80),
            rows=msg.get("rows", 24),
            shell=msg.get("shell"),  # nosec B604 - terminal tool intentionally opens requested shell.
            env=msg.get("env"),
        )
        return {"ok": True, "data": {"session_id": _sid}}
    except Exception as e:
        return {"ok": False, "error": f"Failed to open terminal: {e}"}


def _h_close_terminal(ctx, msg, on_output=None):
    _sid = msg.get("session_id", "")
    if not _sid:
        return {"ok": False, "error": "Missing session_id"}
    if _sid.startswith("local_term_"):
        _fwd = _fwd_local_term(ctx, msg)
        if _fwd is not None:
            return _fwd
    ok = ctx.term_mgr.close(_sid)
    return {"ok": ok, "error": "" if ok else "Session not found"}


def _h_write_terminal(ctx, msg, on_output=None):
    _sid = msg.get("session_id", "")
    if _sid.startswith("local_term_"):
        _fwd = _fwd_local_term(ctx, msg)
        if _fwd is not None:
            return _fwd
    _ok, _err = ctx.term_mgr.write(_sid, msg.get("data", ""))
    return {"ok": True} if _ok else {"ok": False, "error": _err}


def _h_resize_terminal(ctx, msg, on_output=None):
    _sid = msg.get("session_id", "")
    if _sid.startswith("local_term_"):
        _fwd = _fwd_local_term(ctx, msg)
        if _fwd is not None:
            return _fwd
    _ok, _err = ctx.term_mgr.resize(
        _sid, cols=msg.get("cols", 80), rows=msg.get("rows", 24))
    return {"ok": True} if _ok else {"ok": False, "error": _err}


def _h_list_terminals(ctx, msg, on_output=None):
    return {"ok": True, "data": {"sessions": ctx.term_mgr.list()}}


def _h_mcp_terminal_inject(ctx, msg, on_output=None):
    try:
        from pawflow_relay.mcp_terminal_inject import inject
        return {"ok": True, "data": inject(
            str(msg.get("terminal_kind") or ""),
            str(msg.get("terminal_target") or ""),
            str(msg.get("terminal_secret") or ""),
            str(msg.get("terminal_state_path") or ""),
            str(msg.get("message_id") or ""),
            str(msg.get("content") or ""),
        )}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _h_http_proxy(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED
    return _act_http_proxy(msg, on_output=on_output)


def _h_start_code_server(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED
    return _cs_start(ctx.state, msg, ctx.root_dir)


def _h_cs_ws_open(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED

    def _cs_send(_frame, _opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(ctx.ws_sock_ref[0], _frame, _opcode)
    return _cs_ws_open(ctx.state, msg, _cs_send)


def _h_cs_ws_send(ctx, msg, on_output=None):
    return _cs_ws_send(ctx.state, msg)


def _h_cs_ws_close(ctx, msg, on_output=None):
    return _cs_ws_close(ctx.state, msg)


def _h_stop_code_server(ctx, msg, on_output=None):
    return _cs_stop(ctx.state)


def _h_egress_open(ctx, msg, on_output=None):
    def _eg_frame(_frame, _opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(ctx.ws_sock_ref[0], _frame, _opcode)
    return _eg_open(ctx.state, msg, _eg_frame,
                    allow_local=ctx.allow_local, allow_exec=ctx.allow_exec)


def _h_egress_send(ctx, msg, on_output=None):
    return _eg_send(ctx.state, msg)


def _h_egress_close(ctx, msg, on_output=None):
    return _eg_close(ctx.state, msg)


def _h_runtime_listen(ctx, msg, on_output=None):
    def _rt_frame(_frame, _opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(ctx.ws_sock_ref[0], _frame, _opcode)
    return _rt_listen(ctx.state, msg, _rt_frame, allow_exec=ctx.allow_exec)


def _h_runtime_send(ctx, msg, on_output=None):
    return _rt_send(ctx.state, msg)


def _h_runtime_close(ctx, msg, on_output=None):
    return _rt_close(ctx.state, msg)


def _h_start_desktop(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED
    return _dt_start_desktop(ctx.state, msg)


def _h_stop_desktop(ctx, msg, on_output=None):
    return _dt_stop_desktop(ctx.state, msg)


def _h_desktop_status(ctx, msg, on_output=None):
    return _dt_desktop_status(ctx.state)


def _h_website_browser_start(ctx, msg, on_output=None):
    if not ctx.allow_exec or not ctx.allow_automation:
        return {"ok": False, "error": "Website browser extraction is disabled"}
    try:
        return {"ok": True, "data": _website_browser.start_session(
            ctx.state, msg, root_dir=ctx.root_dir,
        )}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _h_browser_console_extract(ctx, msg, on_output=None):
    if not ctx.allow_automation:
        return {"ok": False, "error": "Website browser extraction is disabled"}
    try:
        return {"ok": True, "data": _website_browser.extract_for_state(
            ctx.state, msg, root_dir=ctx.root_dir,
        )}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _h_website_browser_stop(ctx, msg, on_output=None):
    try:
        return {"ok": True, "data": _website_browser.stop_session(
            ctx.state, str(msg.get("session_id") or ""),
        )}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _h_novnc_asset(ctx, msg, on_output=None):
    return _dt_novnc_asset(msg)


def _h_desktop_ws_open(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED

    def _dt_send(_frame, _opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(ctx.ws_sock_ref[0], _frame, _opcode)
    return _dt_ws_open(ctx.state, msg, _dt_send)


def _h_desktop_ws_send(ctx, msg, on_output=None):
    return _dt_ws_send(ctx.state, msg)


def _h_desktop_ws_close(ctx, msg, on_output=None):
    return _dt_ws_close(ctx.state, msg)


def _h_audio_stream_open(ctx, msg, on_output=None):
    if not ctx.allow_exec:
        return _EXEC_DENIED

    def _audio_send(_frame, _opcode=0x01):
        with ctx.send_lock:
            ctx.ws_frame_send(ctx.ws_sock_ref[0], _frame, _opcode)
    return _dt_audio_open(ctx.state, msg, _audio_send)


def _h_audio_stream_close(ctx, msg, on_output=None):
    return _dt_audio_close(ctx.state, msg)


def _h_script_hash(ctx, msg, on_output=None):
    return _act_script_hash()


def _h_update_scripts(ctx, msg, on_output=None):
    return _act_update_scripts(msg)


def _h_service_tunnel(ctx, msg, on_output=None):
    if not ctx.allow_service_tunnels:
        return {"ok": False, "error": "Service tunnels are disabled on this relay"}
    try:
        return {"ok": True, "data": _service_tunnels.handle_action(
            str(msg.get("action") or ""), msg)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _h_scratchdir(ctx, msg, on_output=None):
    try:
        return {"ok": True, "data": _scratchdir.handle(
            str(msg.get("action") or ""), msg,
            workspace_root=ctx.root_dir)}
    except _scratchdir.ScratchDirRelayError as exc:
        return {"ok": False, "error": f"[{exc.code}]: {exc}"}


_DISPATCH = {
    "open_terminal": _h_open_terminal,
    "close_terminal": _h_close_terminal,
    "write_terminal": _h_write_terminal,
    "resize_terminal": _h_resize_terminal,
    "list_terminals": _h_list_terminals,
    "mcp_terminal_inject": _h_mcp_terminal_inject,
    "http_proxy": _h_http_proxy,
    "start_code_server": _h_start_code_server,
    "cs_ws_open": _h_cs_ws_open,
    "cs_ws_send": _h_cs_ws_send,
    "cs_ws_close": _h_cs_ws_close,
    "stop_code_server": _h_stop_code_server,
    "egress_open": _h_egress_open,
    "egress_send": _h_egress_send,
    "egress_close": _h_egress_close,
    "runtime_listen": _h_runtime_listen,
    "runtime_send": _h_runtime_send,
    "runtime_close": _h_runtime_close,
    "start_desktop": _h_start_desktop,
    "stop_desktop": _h_stop_desktop,
    "desktop_status": _h_desktop_status,
    "website_browser_start": _h_website_browser_start,
    "browser_console_extract": _h_browser_console_extract,
    "website_browser_stop": _h_website_browser_stop,
    "novnc_asset": _h_novnc_asset,
    "desktop_ws_open": _h_desktop_ws_open,
    "desktop_ws_send": _h_desktop_ws_send,
    "desktop_ws_close": _h_desktop_ws_close,
    "desktop_audio_open": _h_audio_stream_open,
    "desktop_audio_close": _h_audio_stream_close,
    "script_hash": _h_script_hash,
    "update_scripts": _h_update_scripts,
    "service_tunnel_catalog": _h_service_tunnel,
    "service_tunnel_catalog_save": _h_service_tunnel,
    "service_tunnel_catalog_delete": _h_service_tunnel,
    "service_tunnel_apply": _h_service_tunnel,
    "service_tunnel_stop": _h_service_tunnel,
    "service_tunnel_status": _h_service_tunnel,
    "scratchdir_ensure": _h_scratchdir,
    "scratchdir_status": _h_scratchdir,
    "scratchdir_renew": _h_scratchdir,
    "scratchdir_clear": _h_scratchdir,
    "scratchdir_reconcile": _h_scratchdir,
}


def _handle_auth_login(ctx, msg, action):
    """Per-CLI auth login (claude/codex/gemini): forward in Docker, else run."""
    host_helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
    if host_helper:
        return ctx.forward_to_host_helper(
            host_helper, msg, ctx.ws_sock_ref[0], _locked_send(ctx))

    def _send_progress(data):
        if ctx.ws_sock_ref[0]:
            progress = json.dumps({
                "type": "progress",
                "request_id": msg.get("request_id", ""),
                "data": data,
            }).encode("utf-8")
            try:
                ctx.ws_frame_send(ctx.ws_sock_ref[0], progress)
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
    _login_fn = {
        "claude_auth_login": _claude_auth_login,
        "codex_auth_login": _codex_auth_login,
        "gemini_auth_login": _gemini_auth_login,
    }[action]
    try:
        result = _login_fn(msg, send_progress=_send_progress)
        if "error" in result:
            return {"ok": False, "error": result["error"]}
        return {"ok": True, "data": result}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def execute_command(ctx, msg, on_output=None):
    action = msg.get("action", "")
    rel_path = msg.get("path", ".")

    # Token already validated at WS connect time — no per-command secret check

    if ctx.readonly and action in _WRITE_ACTIONS:
        return {"ok": False, "error": "Operation not allowed in readonly mode"}

    scratch_ticket = msg.get("scratchdir")
    if scratch_ticket and msg.get("local", False):
        return {
            "ok": False,
            "error": (
                "[scratchdir_scope_bypass]: local=true cannot be used "
                "with ScratchDir"),
        }

    # Encryption ops (phase 5b/6) -- opt-in: only when the server sends one
    # of these new actions. A relay that never receives them is unaffected.
    try:
        from pawflow_relay import key_ops as _key_ops
    except Exception:
        _key_ops = None
    if _key_ops is not None and _key_ops.is_key_action(action):
        return _key_ops.handle(action, msg)

    if action.startswith("service_tunnel_") and not ctx.allow_service_tunnels:
        return {"ok": False, "error": "Service tunnels are disabled on this relay"}

    if action.startswith("service_tunnel_") and msg.get("local", False):
        if not os.environ.get("PAWFLOW_HOST_HELPER", ""):
            return {"ok": False, "error": "Host service tunnels require Relay Desktop host forwarding"}
        return _forward(ctx, msg)

    if msg.get("local", False):
        if not ctx.allow_local:
            return {"ok": False, "error": "Local execution disabled. Start relay with --allow-local"}
        _host_helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
        if not _host_helper:
            return {"ok": False, "error": "Local execution requested but host helper is unavailable"}
        return _forward(ctx, msg)

    operation_root = ctx.root_dir
    scratch_root = ""
    if scratch_ticket:
        try:
            operation_root, abs_path = _scratchdir.resolve_operation(
                action, msg, workspace_root=ctx.root_dir)
            scratch_root = operation_root
        except _scratchdir.ScratchDirRelayError as exc:
            return {"ok": False, "error": f"[{exc.code}]: {exc}"}
    else:
        abs_path = ctx.resolve(rel_path)
        if abs_path is None:
            return {"ok": False, "error": f"Path traversal blocked: {rel_path}"}

    # Host-level action: per-CLI auth login (claude / codex / gemini).
    if action in ("claude_auth_login", "codex_auth_login", "gemini_auth_login"):
        return _handle_auth_login(ctx, msg, action)

    # Order-independent pure actions (terminal, code-server, desktop VNC, WS
    # tunnels, script sync). Safe to consult here: none are in
    # _EXPLICITLY_LOCAL nor start with "screen_", and local-flagged messages
    # already returned above.
    _handler = _DISPATCH.get(action)
    if _handler is not None:
        return _handler(ctx, msg, on_output)

    # ── Forward local screen/desktop to host helper if in Docker ────
    _explicitly_local = action in _EXPLICITLY_LOCAL
    _screen_with_flag = action.startswith("screen_") and msg.get("local", False)
    _host_helper = os.environ.get("PAWFLOW_HOST_HELPER", "")
    if (_explicitly_local or _screen_with_flag) and _host_helper:
        return _forward(ctx, msg)

    # Local desktop (host screen) — reached only when no host helper is set,
    # so the action runs in this process. Kept after the forward block above.
    if action == "start_local_desktop":
        return _dt_start_local_desktop(ctx.state, msg)
    if action == "stop_local_desktop":
        return _dt_stop_local_desktop(ctx.state, msg)
    if action == "local_screen_check":
        return _dt_local_screen_check(ctx.allow_local_screen)

    # Generic local=True forward: any action with local=true runs on the
    # user's host (via PawCode CLI helper), not in this relay container.
    # STRICT: local=True is a contract — fail loud rather than silently
    # running inside the relay container's network namespace. (In practice
    # the local=True gate at the top already returned, so this is a defensive
    # backstop that documents the contract.)
    if msg.get("local"):
        _hh = os.environ.get("PAWFLOW_HOST_HELPER", "")
        if not _hh:
            return {
                "ok": False,
                "error": (
                    "local=True requested but PAWFLOW_HOST_HELPER is "
                    "not configured on the relay container. "
                    "Host-forwarding is required for this action "
                    "(e.g. http_fetch to the user's localhost). "
                    "Restart the relay via the managed path so the "
                    "host-helper thread starts and the env var is "
                    "propagated."),
            }
        if not ctx.ws_sock_ref[0]:
            return {
                "ok": False,
                "error": (
                    "local=True requested but the relay's WS to the "
                    "server is not alive — cannot stream progress "
                    "back from the host helper."),
            }
        return _forward(ctx, msg)

    from fs_actions import ACTIONS as _FS_ACTIONS
    handler_func = _FS_ACTIONS.get(action)
    if not handler_func:
        return {"ok": False, "error": f"Unknown action: {action}"}

    try:
        if action in ("exec", "exec_stream"):
            result = handler_func(operation_root, abs_path, msg,
                                   allow_exec=ctx.allow_exec,
                                   **({"on_output": on_output} if action == "exec_stream" and on_output else {}))
        elif action == "http_fetch":
            # http_fetch: stream chunks when the caller wired on_output (LLM
            # proxy, SSE relay), else run in sync mode so the action returns
            # {status, headers, body} inline (Pixazo polling, generic GET).
            if on_output:
                def _on_chunk(kind, data):
                    on_output(kind, data)
                result = handler_func(operation_root, abs_path, msg,
                                       on_chunk=_on_chunk)
            else:
                result = handler_func(operation_root, abs_path, msg)
        else:
            result = handler_func(operation_root, abs_path, msg)
        if scratch_ticket and action in _WRITE_ACTIONS:
            _scratchdir.validate_operation(
                action, msg, workspace_root=ctx.root_dir)
        if scratch_root:
            result = _scratchdir.redact_result(result, scratch_root)
        return {"ok": True, "data": result}
    except _scratchdir.ScratchDirRelayError as exc:
        return {"ok": False, "error": f"[{exc.code}]: {exc}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
