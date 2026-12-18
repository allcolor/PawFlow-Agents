"""AgentLoopTask actions - admin settings."""

import json
import subprocess  # nosec B404 - only for the SubprocessError type
import threading
from typing import Any, Dict, List

from core import FlowFile

# The System Parameters dialog saves every row at once, in parallel. Saving a
# relay limit and applying both limits of its kind with docker update must
# run one at a time: otherwise a request can apply the other limit's old value
# after the request that changed it.
_RELAY_LIMIT_LOCK = threading.Lock()


SYSTEM_PARAM_MANIFEST: List[Dict[str, Any]] = [
    {
        "key": "embedding_llm_service",
        "type": "service_ref",
        "service_type": "llmConnection",
        "storage": "param",
        "scope": "global",
        "section": "Memory",
        "label": "Memory embedding LLM service",
        "description": "Embedding-capable LLM service used by memory embeddings.",
        "apply": "immediate",
    },
    {
        "key": "PAWFLOW_USE_RTK",
        "type": "boolean",
        "storage": "param",
        "scope": "global",
        "section": "Tools",
        "label": "Use RTK relay rewriting",
        "description": "Enables RTK command/path rewriting for compatible relay tools.",
        "apply": "immediate",
    },
    {
        "key": "server_relay_cpus",
        "type": "text",
        "storage": "param",
        "scope": "global",
        "section": "Server relays",
        "label": "Workspace relay CPUs",
        "description": "CPU limit of server-managed workspace relays (e.g. 4).",
        "apply": "live: running relays updated",
    },
    {
        "key": "server_relay_memory",
        "type": "text",
        "storage": "param",
        "scope": "global",
        "section": "Server relays",
        "label": "Workspace relay memory",
        "description": "Memory limit of server-managed workspace relays (e.g. 6g); swap is twice that.",
        "apply": "live: running relays updated",
    },
    {
        "key": "server_relay_minimal_cpus",
        "type": "text",
        "storage": "param",
        "scope": "global",
        "section": "Server relays",
        "label": "Minimal relay CPUs",
        "description": "CPU limit of protected minimal execution relays (e.g. 1).",
        "apply": "live: running relays updated",
    },
    {
        "key": "server_relay_minimal_memory",
        "type": "text",
        "storage": "param",
        "scope": "global",
        "section": "Server relays",
        "label": "Minimal relay memory",
        "description": "Memory limit of protected minimal execution relays (e.g. 512m).",
        "apply": "live: running relays updated",
    },
]

_MANIFEST_BY_KEY = {item["key"]: item for item in SYSTEM_PARAM_MANIFEST}

# One admin image workflow at a time across CLI and relay images. Their own
# build locks protect individual Docker commands; this lock covers the full
# build → relay recreation → PawFlow restart chain.
_IMAGE_UPDATE_LOCK = threading.Lock()


def _is_admin(flowfile: FlowFile) -> bool:
    return "admin" in (flowfile.get_attribute("http.auth.roles") or "")


def _json(flowfile: FlowFile, payload: Dict[str, Any], status: str = "200"):
    flowfile.set_content(json.dumps(payload, ensure_ascii=False).encode())
    if status != "200":
        flowfile.set_attribute("http.response.status", status)
    return [flowfile]


def _require_admin(flowfile: FlowFile):
    if _is_admin(flowfile):
        return None
    return _json(flowfile, {"error": "Requires admin role"}, "403")


def _role(value: str):
    from core.security import Role
    raw = str(value or "user").strip().lower()
    if raw not in {"admin", "user"}:
        raise ValueError(f"Invalid role '{value}'")
    return Role(raw)


def _users_with_identities():
    from core.identity_service import IdentityService
    from core.security import SecurityManager

    sm = SecurityManager.get_instance()
    identities = IdentityService.instance().list_all()
    users = []
    for user in sm.list_users():
        username = user.get("username", "")
        user["identities"] = identities.get(username, {})
        users.append(user)
    return users


def _managed_server_relays():
    """Return every managed relay with its admin-controlled local flag."""
    from core import admin_scope
    from core.service_registry import ServiceRegistry

    registry = ServiceRegistry.get_instance()
    conv_index = admin_scope.conv_index()
    conv_pairs = [(item.get("owner", ""), conv_id)
                  for conv_id, item in conv_index.items() if item.get("owner")]
    relays = []
    for scope, scope_id, owner_id, conv_id in registry.iter_all_scopes(
            conv_pairs=conv_pairs):
        for service_id, sdef in sorted(registry.get_all(scope, scope_id).items()):
            config = sdef.config or {}
            if sdef.service_type != "relay" or not config.get("server_managed"):
                continue
            relays.append({
                "service_id": service_id,
                "physical_id": config.get("server_physical_id") or service_id,
                "physical_name": config.get("server_physical_name") or f"{service_id} (physical)",
                "physical_revision": config.get("server_physical_revision"),
                "physical_enabled": sdef.enabled,
                "physical_configured": bool(config.get("server_physical_id")),
                "workspace_dir": config.get("server_workspace_dir", ""),
                "workspace": "/workspace",
                "mode": config.get("mode", "readwrite"),
                "scope": scope,
                "scope_id": scope_id,
                "owner_id": owner_id,
                "conversation_id": conv_id,
                "conversation_title": conv_index.get(conv_id, {}).get("title", ""),
                "connected": registry.is_connected(scope, scope_id, service_id),
                "server_local_exec": bool(config.get("server_local_exec")),
                "allow_service_tunnels": bool(
                    config.get("allow_service_tunnels")),
            })
    return relays


def _managed_server_physicals(relays):
    """Project the management hierarchy without registering physical endpoints.

    A legacy single-directory service is one logical child of its physical
    manager. Reading this view leaves service IDs, configuration and bindings
    unchanged. The scope is part of the key so ownership never crosses users.
    """
    groups = {}
    for relay in relays:
        key = (relay["scope"], relay["scope_id"], relay["physical_id"])
        if key not in groups:
            groups[key] = {
                "physical_id": relay["physical_id"],
                "name": relay["physical_name"],
                "revision": relay.get("physical_revision"),
                "enabled": relay.get("physical_enabled", True),
                "configured": relay.get("physical_configured", False),
                "scope": relay["scope"],
                "scope_id": relay["scope_id"],
                "owner_id": relay["owner_id"],
                "conversation_id": relay["conversation_id"],
                "conversation_title": relay["conversation_title"],
                "logical_relays": [],
            }
        groups[key]["logical_relays"].append(relay)
    for group in groups.values():
        connected = [relay["connected"] for relay in group["logical_relays"]]
        group["status"] = (
            "connected" if all(connected) else "partial" if any(connected) else "disconnected")
    return list(groups.values())


def _set_global_param(key: str, value: Any):
    from core.config_store import ConfigStore
    from core.paths import GLOBAL_PARAMS_FILE

    ConfigStore.set_param(GLOBAL_PARAMS_FILE, key, value)


def _set_relay_limit(flowfile, key: str, raw_value: Any):
    """Save a relay CPU/memory limit and apply it to the running relays.

    Only a changed value touches the containers: the dialog saves every row
    on each Save, and an unchanged row must not call docker update.
    """
    from core import server_relay_limits as limits

    # An environment override wins and is never saved: compare with it before
    # validating, so the value the server really uses is always accepted.
    forced = limits.env_override(key)
    if forced:
        if str(raw_value or "").strip().lower() != forced.strip().lower():
            return _json(flowfile, {
                "error": f"{key} is set to {forced} by PAWFLOW_{key.upper()} "
                         "in the server environment; change it there"}, "400")
        return _json(flowfile, {"ok": True})
    try:
        value = limits.normalize_limit(key, raw_value)
    except ValueError as exc:
        return _json(flowfile, {"error": str(exc)}, "400")
    result: Dict[str, Any] = {"ok": True}
    with _RELAY_LIMIT_LOCK:
        previous = limits.effective_limit(key)
        _set_global_param(key, value)
        if value != previous:
            try:
                result["applied"] = limits.apply_running_limits(
                    limits.RELAY_LIMIT_KEYS[key][0])
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                result["apply_error"] = str(exc)
    return _json(flowfile, result)


def _publish_conv_event(conversation_id: str, event: str, payload: Dict[str, Any]):
    if not conversation_id:
        return
    from core.conversation_event_bus import ConversationEventBus
    ConversationEventBus.instance().publish_event(conversation_id, event, payload)


def _publish_build_event(conversation_id: str, payload: Dict[str, Any]):
    _publish_conv_event(conversation_id, "cli_image_build", payload)


def _throttled(emit, interval: float = 0.5):
    """Wrap a progress emitter so it fires at most once per ``interval``.

    A build emits thousands of lines and the dialog only ever shows the latest.
    """
    import time

    last = [0.0]

    def _emit(line: str):
        now = time.monotonic()
        if now - last[0] < interval:
            return
        last[0] = now
        emit(line)

    return _emit


def _start_cli_image_rebuild(force: bool, conversation_id: str, user_id: str,
                             workflow_claimed: bool = False):
    """Run the CLI tools image rebuild in a background thread.

    The build outlives the action call (minutes), so the action acks immediately
    and progress arrives on the conversation's SSE channel as `cli_image_build`
    events. A successful build launches the detached PawFlow restarter so stale
    warm CLI containers cannot keep serving the previous image.
    """
    import logging
    import threading

    from core import update_manager

    logger = logging.getLogger(__name__)
    # docker build runs against the host socket: effectively root on the machine.
    # Trace who triggered it, with what, alongside the build output itself.
    logger.info("[update] CLI image rebuild requested by %s (force=%s, image=%s)",
                user_id or "?", force, update_manager.cli_image_name())

    def _run():
        _on_output = _throttled(lambda line: _publish_build_event(
            conversation_id, {"status": "progress", "line": line}))

        _publish_build_event(conversation_id, {"status": "started", "forced": force})
        try:
            result = update_manager.rebuild_cli_image(force=force, on_output=_on_output)
        except Exception as exc:
            logger.error("[update] CLI image rebuild crashed: %s", exc, exc_info=True)
            _publish_build_event(conversation_id, {"status": "error", "error": str(exc)})
            return
        logger.info("[update] CLI image rebuild finished by %s: ok=%s exit=%s",
                    user_id or "?", result.get("ok"), result.get("exit_code"))
        _publish_build_event(conversation_id, {
            "status": "built" if result.get("ok") else "error",
            "forced": force,
            "image": result.get("image", ""),
            "exit_code": result.get("exit_code"),
            "output": result.get("output", ""),
        })
        if not result.get("ok"):
            return
        restart = update_manager.restart_server()
        if not restart.get("ok"):
            _publish_build_event(conversation_id, {
                "status": "error", "phase": "restart",
                "error": restart.get("reason", "Server restart failed"),
            })
            return
        _publish_build_event(conversation_id, {"status": "restarting", **restart})

    def _guarded_run():
        try:
            _run()
        finally:
            if workflow_claimed:
                _IMAGE_UPDATE_LOCK.release()

    threading.Thread(target=_guarded_run, name="cli-image-rebuild", daemon=True).start()


def _start_relay_image_rebuild(key: str, force: bool, conversation_id: str, user_id: str,
                               workflow_claimed: bool = False):
    """Rebuild a relay image in a background thread.

    Progress arrives as `relay_image_build` events. After a successful build the
    same workflow recreates every managed relay, then restarts PawFlow so the UI
    has one terminal outcome instead of two disconnected admin operations.
    """
    import logging
    import threading

    from core import update_manager

    logger = logging.getLogger(__name__)
    logger.info("[update] Relay image rebuild requested by %s (image=%s, force=%s, tag=%s)",
                user_id or "?", key, force, update_manager.relay_image_name(key))

    def _emit(payload: Dict[str, Any]):
        _publish_conv_event(conversation_id, "relay_image_build", {"image_key": key, **payload})

    def _run():
        _on_output = _throttled(lambda line: _emit({"status": "progress", "line": line}))
        _emit({"status": "started", "forced": force})
        try:
            result = update_manager.rebuild_relay_image(key, force=force, on_output=_on_output)
        except Exception as exc:
            logger.error("[update] Relay image rebuild crashed: %s", exc, exc_info=True)
            _emit({"status": "error", "error": str(exc)})
            return
        logger.info("[update] Relay image rebuild finished by %s: image=%s ok=%s exit=%s",
                    user_id or "?", key, result.get("ok"), result.get("exit_code"))
        _emit({
            "status": "built" if result.get("ok") else "error",
            "forced": force,
            "image": result.get("image", ""),
            "exit_code": result.get("exit_code"),
            "output": result.get("output", ""),
        })
        if not result.get("ok"):
            return
        _emit({"status": "relay_restart_started"})
        try:
            relays = update_manager.restart_server_relays(
                on_progress=lambda p: _emit({"status": "relay_restart_progress", **p}))
        except Exception as exc:
            logger.error("[update] Relay restart after rebuild crashed: %s", exc,
                         exc_info=True)
            _emit({"status": "error", "phase": "relay_restart", "error": str(exc)})
            return
        if not relays.get("ok"):
            _emit({"status": "error", "phase": "relay_restart",
                   "error": "One or more relays could not be recreated",
                   **relays})
            return
        _emit({"status": "relays_restarted", **relays})
        restart = update_manager.restart_server()
        if not restart.get("ok"):
            _emit({"status": "error", "phase": "restart",
                   "error": restart.get("reason", "Server restart failed")})
            return
        _emit({"status": "restarting", **restart})

    def _guarded_run():
        try:
            _run()
        finally:
            if workflow_claimed:
                _IMAGE_UPDATE_LOCK.release()

    threading.Thread(target=_guarded_run, name="relay-image-rebuild", daemon=True).start()


def _start_relay_restart(conversation_id: str, user_id: str):
    """Recreate every server relay container in a background thread.

    Each relay is briefly unavailable while its container is replaced; the
    workspace, the volumes and the relay identity survive the operation.
    Progress arrives as `relay_restart` events, one per relay.
    """
    import logging
    import threading

    from core import update_manager

    logger = logging.getLogger(__name__)
    logger.info("[update] Server relay restart requested by %s", user_id or "?")

    def _emit(payload: Dict[str, Any]):
        _publish_conv_event(conversation_id, "relay_restart", payload)

    def _run():
        _emit({"status": "started"})
        try:
            result = update_manager.restart_server_relays(
                on_progress=lambda p: _emit({"status": "progress", **p}))
        except Exception as exc:
            logger.error("[update] Server relay restart crashed: %s", exc, exc_info=True)
            _emit({"status": "error", "error": str(exc)})
            return
        logger.info("[update] Server relay restart finished by %s: %s/%s recreated",
                    user_id or "?", result.get("restarted"), result.get("total"))
        _emit({"status": "done", **result})

    threading.Thread(target=_run, name="relay-restart", daemon=True).start()


def _handle_admin_settings(self, action, body, store, user_id, flowfile):
    """Handle admin settings actions. Returns [flowfile] or None."""

    if action == "admin_users_list":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        return _json(flowfile, {"users": _users_with_identities()})

    if action == "admin_user_create":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        password = str(body.get("password", "") or "")
        if not username or not password:
            return _json(flowfile, {"error": "username and password are required"}, "400")
        try:
            from core.security import SecurityManager
            sm = SecurityManager.get_instance()
            user = sm.create_user(
                username, password, _role(body.get("role", "user")),
                email=str(body.get("email", "") or ""),
                display_name=str(body.get("display_name", "") or ""),
            )
            if body.get("enabled") is False:
                sm.update_user(username, enabled=False)
            payload = {k: v for k, v in user.to_dict().items() if k != "password_hash"}
            return _json(flowfile, {"ok": True, "user": payload})
        except Exception as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_user_update":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        if not username:
            return _json(flowfile, {"error": "Missing username"}, "400")
        try:
            kwargs: Dict[str, Any] = {}
            if "role" in body:
                kwargs["role"] = _role(body.get("role"))
            for key in ("enabled", "email", "display_name"):
                if key in body:
                    kwargs[key] = body.get(key)
            from core.security import SecurityManager
            SecurityManager.get_instance().update_user(username, **kwargs)
            return _json(flowfile, {"ok": True})
        except Exception as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_user_reset_password":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        password = str(body.get("password", "") or "")
        if not username or not password:
            return _json(flowfile, {"error": "username and password are required"}, "400")
        try:
            from core.security import SecurityManager
            SecurityManager.get_instance().update_user(username, password=password)
            return _json(flowfile, {"ok": True})
        except Exception as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_user_delete":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        if not username:
            return _json(flowfile, {"error": "Missing username"}, "400")
        try:
            from core.security import SecurityManager
            SecurityManager.get_instance().delete_user(username)
            return _json(flowfile, {"ok": True})
        except Exception as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_identity_link":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        channel = str(body.get("channel", "") or "").strip()
        channel_id = str(body.get("channel_id", "") or "").strip()
        old_channel = str(body.get("old_channel", "") or "").strip()
        if not username or not channel or not channel_id:
            return _json(flowfile, {"error": "username, channel, and channel_id are required"}, "400")
        from core.security import SecurityManager
        if not SecurityManager.get_instance().get_user(username):
            return _json(flowfile, {"error": "user does not exist"}, "400")
        from core.identity_service import IdentityService
        ids = IdentityService.instance()
        old_channel_id = ids.get_channel_id(username, old_channel) if old_channel else ""
        if old_channel and old_channel != channel and old_channel_id == channel_id:
            ids.unlink(username, old_channel)
        ok = ids.link(username, channel, channel_id)
        if not ok:
            return _json(flowfile, {"error": "identity is already linked to another user"}, "409")
        if old_channel and old_channel != channel and old_channel_id != channel_id:
            ids.unlink(username, old_channel)
        return _json(flowfile, {"ok": True})

    if action == "admin_identity_unlink":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        username = str(body.get("username", "") or "").strip()
        channel = str(body.get("channel", "") or "").strip()
        if not username or not channel:
            return _json(flowfile, {"error": "username and channel are required"}, "400")
        from core.identity_service import IdentityService
        ok = IdentityService.instance().unlink(username, channel)
        return _json(flowfile, {"ok": ok})

    if action == "admin_oauth_tokens_list":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import oauth_invite_tokens
        return _json(flowfile, {"tokens": oauth_invite_tokens.list_tokens()})

    if action == "admin_oauth_token_create":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        role = str(body.get("role", "user") or "user").strip()
        link_username = str(body.get("link_username", "") or "").strip()
        try:
            ttl_seconds = int(body.get("ttl_seconds", 3600) or 3600)
        except (TypeError, ValueError):
            return _json(flowfile, {"error": "ttl_seconds must be an integer"}, "400")
        if ttl_seconds < 60:
            return _json(flowfile, {"error": "ttl_seconds must be at least 60"}, "400")
        try:
            _role(role)
            if link_username:
                from core.security import SecurityManager
                if not SecurityManager.get_instance().get_user(link_username):
                    return _json(flowfile, {"error": "link user does not exist"}, "400")
            from core import oauth_invite_tokens
            token = oauth_invite_tokens.create_token(
                role=role,
                link_username=link_username,
                ttl_seconds=ttl_seconds,
                created_by=user_id,
            )
            return _json(flowfile, {"ok": True, "token": token})
        except Exception as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_oauth_token_revoke":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        token_id = str(body.get("token_id", "") or "").strip()
        if not token_id:
            return _json(flowfile, {"error": "Missing token_id"}, "400")
        from core import oauth_invite_tokens
        return _json(flowfile, {"ok": oauth_invite_tokens.revoke_token(token_id)})

    if action == "system_params_get":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core.expression import _load_global_parameters
        from core import server_relay_limits as limits
        current = _load_global_parameters()
        values = {}
        manifest = []
        for item in SYSTEM_PARAM_MANIFEST:
            key = item["key"]
            entry = dict(item)
            if key in limits.RELAY_LIMIT_KEYS:
                values[key] = limits.effective_limit(key)
                if limits.env_override(key):
                    entry["locked"] = f"Set by PAWFLOW_{key.upper()} in the server environment"
            else:
                values[key] = str(current.get(key, ""))
            manifest.append(entry)
        return _json(flowfile, {"manifest": manifest, "values": values})

    if action == "system_param_set":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        key = str(body.get("key", "") or "").strip()
        if key not in _MANIFEST_BY_KEY:
            return _json(flowfile, {"error": f"Unsupported system parameter '{key}'"}, "400")
        from core import server_relay_limits as limits
        if key in limits.RELAY_LIMIT_KEYS:
            return _set_relay_limit(flowfile, key, body.get("value", ""))
        _set_global_param(key, body.get("value", ""))
        return _json(flowfile, {"ok": True})

    if action.startswith("admin_server_physical_"):
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core.server_physical_config import normalize_scope
        from core.server_physical_relay import physical_manager
        from core.service_registry import ServiceRegistry

        operation = action.removeprefix("admin_server_physical_")
        if operation not in {"get", "save", "start", "stop", "restart", "delete", "operation"}:
            return _json(flowfile, {"error": "Unknown physical relay action"}, "400")
        try:
            scope, scope_id = normalize_scope(body.get("scope"), body.get("scope_id", ""))
            registry = ServiceRegistry.get_instance()
            registry.get_all(scope, scope_id)
            manager = physical_manager(registry)
            physical_id = body.get("physical_id", "")
            if not isinstance(physical_id, str) or (
                    not physical_id and operation not in {"save", "operation"}):
                raise ValueError("physical_id is required")
            if operation == "operation":
                state = manager.operation(body.get("operation_id", ""))
                if (state["scope"], state["scope_id"]) != (scope, scope_id):
                    raise ValueError("Physical relay operation scope mismatch")
                return _json(flowfile, state)
            if operation == "get":
                return _json(flowfile, manager.describe(scope, scope_id, physical_id))
            if physical_id:
                owner_id = manager._get(scope, scope_id, physical_id)["user_id"]
            elif scope == "conv":
                from core.admin_scope import conv_index
                owner_id = conv_index().get(scope_id, {}).get("owner")
                if not owner_id:
                    raise ValueError("Conversation was not found")
            elif scope == "user":
                from core.security import SecurityManager
                if scope_id not in {u["username"] for u in SecurityManager.get_instance().list_users()}:
                    raise ValueError("User was not found")
                owner_id = scope_id
            else:
                owner_id = ""
            result = manager.submit(
                operation, scope, scope_id, physical_id, body=body, user_id=owner_id)
            return _json(flowfile, result, "202")
        except (KeyError, ValueError) as exc:
            return _json(flowfile, {"error": str(exc)}, "400")

    if action == "admin_server_relays_list":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        relays = _managed_server_relays()
        return _json(flowfile, {
            "relays": relays,
            "physicals": _managed_server_physicals(relays),
        })

    if action == "admin_server_relay_local_exec_set":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        service_id = str(body.get("service_id", "") or "").strip()
        scope = str(body.get("scope", "") or "").strip()
        scope_id = str(body.get("scope_id", "") or "")
        if (not service_id or scope not in {"global", "user", "conv"}
                or (scope != "global" and not scope_id)):
            return _json(
                flowfile,
                {"error": "service_id, a valid scope, and its scope_id are required"},
                "400")
        if "enabled" not in body or not isinstance(body.get("enabled"), bool):
            return _json(flowfile, {"error": "enabled must be a boolean"}, "400")
        enabled = body["enabled"]
        try:
            from core.service_registry import ServiceRegistry
            ServiceRegistry.get_instance().set_managed_relay_server_local_exec(
                scope, scope_id, service_id, enabled)
        except (KeyError, ValueError) as exc:
            return _json(flowfile, {"error": str(exc)}, "400")
        return _json(flowfile, {
            "ok": True,
            "service_id": service_id,
            "server_local_exec": enabled,
        })

    if action == "admin_server_relay_service_tunnels_set":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        service_id = str(body.get("service_id", "") or "").strip()
        scope = str(body.get("scope", "") or "").strip()
        scope_id = str(body.get("scope_id", "") or "")
        if (not service_id or scope not in {"global", "user", "conv"}
                or (scope != "global" and not scope_id)):
            return _json(
                flowfile,
                {"error": "service_id, a valid scope, and its scope_id are required"},
                "400")
        if "enabled" not in body or not isinstance(body.get("enabled"), bool):
            return _json(flowfile, {"error": "enabled must be a boolean"}, "400")
        enabled = body["enabled"]
        try:
            from core.service_registry import ServiceRegistry
            ServiceRegistry.get_instance().set_managed_relay_service_tunnels(
                scope, scope_id, service_id, enabled)
        except (KeyError, ValueError) as exc:
            return _json(flowfile, {"error": str(exc)}, "400")
        return _json(flowfile, {
            "ok": True,
            "service_id": service_id,
            "allow_service_tunnels": enabled,
        })

    if action == "admin_check_updates":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        report = update_manager.check_updates()
        report["build_running"] = update_manager.cli_build_running()
        report["relay_build_running"] = update_manager.relay_build_running()
        report["relay_restart_running"] = update_manager.relay_restart_running()
        report["relay_images"] = [
            {"key": t["key"], "label": t["label"],
             "image": update_manager.relay_image_name(t["key"])}
            for t in update_manager.RELAY_BUILD_TARGETS]
        return _json(flowfile, report)

    if action == "admin_rebuild_cli_image":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        if not _IMAGE_UPDATE_LOCK.acquire(blocking=False):
            return _json(flowfile, {"error": "An image update workflow is already running"}, "409")
        try:
            restart = update_manager.server_restart_preflight()
        except Exception:
            _IMAGE_UPDATE_LOCK.release()
            raise
        if not restart.get("ok"):
            _IMAGE_UPDATE_LOCK.release()
            return _json(flowfile, {"error": restart.get("reason", "Server restart is unavailable")}, "409")
        force = bool(body.get("force"))
        conversation_id = str(body.get("conversation_id", "") or "")
        try:
            _start_cli_image_rebuild(force, conversation_id, user_id, workflow_claimed=True)
        except Exception:
            _IMAGE_UPDATE_LOCK.release()
            raise
        return _json(flowfile, {"ok": True, "started": True, "forced": force,
                               "image": update_manager.cli_image_name()})

    if action == "admin_rebuild_relay_image":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        key = str(body.get("image", "") or "")
        try:
            update_manager.relay_build_target(key)
        except ValueError as exc:
            return _json(flowfile, {"error": str(exc)}, "400")
        if not _IMAGE_UPDATE_LOCK.acquire(blocking=False):
            return _json(flowfile, {"error": "An image update workflow is already running"}, "409")
        try:
            restart = update_manager.server_restart_preflight()
        except Exception:
            _IMAGE_UPDATE_LOCK.release()
            raise
        if not restart.get("ok"):
            _IMAGE_UPDATE_LOCK.release()
            return _json(flowfile, {"error": restart.get("reason", "Server restart is unavailable")}, "409")
        force = bool(body.get("force"))
        conversation_id = str(body.get("conversation_id", "") or "")
        try:
            _start_relay_image_rebuild(
                key, force, conversation_id, user_id, workflow_claimed=True)
        except Exception:
            _IMAGE_UPDATE_LOCK.release()
            raise
        return _json(flowfile, {"ok": True, "started": True, "forced": force,
                               "image_key": key,
                               "image": update_manager.relay_image_name(key)})

    if action == "admin_server_update_check":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        return _json(flowfile, update_manager.server_update_preflight())

    if action == "admin_server_update_status":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        return _json(flowfile, update_manager.server_updater_status())

    if action == "admin_server_restart_check":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        return _json(flowfile, update_manager.server_restart_preflight())

    if action == "admin_update_server":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        import logging
        from core import update_manager
        # Restarting kills every running agent turn — the same cost as running
        # `docker compose up -d` by hand. The UI names that cost; the decision
        # is the operator's, so nothing here refuses on their behalf.
        pull_source = bool(body.get("pull_source"))
        logging.getLogger(__name__).warning(
            "[update] Server update requested by %s (pull_source=%s, "
            "%s agent turn(s) in flight)",
            user_id or "?", pull_source,
            update_manager.running_agent_count())
        result = update_manager.update_server(pull_source=pull_source)
        if not result.get("ok"):
            return _json(flowfile, {"error": result.get("reason", "Update refused")}, "409")
        return _json(flowfile, result)

    if action == "admin_restart_relays":
        denied = _require_admin(flowfile)
        if denied:
            return denied
        from core import update_manager
        if update_manager.relay_restart_running():
            return _json(flowfile, {"error": "A relay restart is already running"}, "409")
        conversation_id = str(body.get("conversation_id", "") or "")
        _start_relay_restart(conversation_id, user_id)
        return _json(flowfile, {"ok": True, "started": True})

    return None
