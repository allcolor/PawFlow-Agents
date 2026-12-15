"""AgentLoopTask actions — misc (model, theme, effort, fast, plan, doctor, fork)"""

import json
import logging


logger = logging.getLogger(__name__)


def _handle_misc(self, action, body, store, user_id, flowfile):
    """Handle misc actions. Returns [flowfile] or None."""

    if action == "model":
        model_value = body.get("model", "").strip()
        agent_name = body.get("agent", "").strip()
        conv_id = body.get("conversation_id", "")
        override_key = f"model_override:{agent_name}"
        if not model_value or model_value == "reset":
            if conv_id:
                store.set_extra(conv_id, override_key, None, user_id=user_id)
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Model override cleared for '{agent_name}'. Using default model.",
            }).encode())
        else:
            if conv_id:
                store.set_extra(conv_id, override_key, model_value, user_id=user_id)
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Model for '{agent_name}' set to '{model_value}' in this conversation.",
                "model": model_value,
            }).encode())
        return [flowfile]

    if action == "theme":
        conv_id = body.get("conversation_id", "")
        css = body.get("css", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        store.set_extra(conv_id, "custom_css", css, user_id=user_id)
        try:
            from core.conversation_event_bus import ConversationEventBus
            ConversationEventBus.instance().publish_event(
                conv_id, "theme", {"css": css})
        except Exception:
            logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
        flowfile.set_content(json.dumps({
            "ok": True, "message": "Theme applied",
            "css_length": len(css),
        }).encode())
        return [flowfile]

    # ── /effort ──
    if action == "set_effort":
        conv_id = body.get("conversation_id", "")
        value = body.get("value", "").strip()
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        if value == "reset":
            store.set_extra(conv_id, "effort_override", None, user_id=user_id)
            flowfile.set_content(json.dumps({
                "ok": True, "message": "Effort override cleared. Using default.",
            }).encode())
        else:
            # Value can be a number or an expression like ${effort}
            store.set_extra(conv_id, "effort_override", value, user_id=user_id)
            # Resolve for display
            from core.expression import resolve_value
            display = resolve_value(value, owner=user_id,
                                    conversation_id=conv_id) or value
            _labels = {"0": "low", "5000": "medium", "10000": "high", "20000": "max"}
            label = _labels.get(display, f"budget={display}")
            flowfile.set_content(json.dumps({
                "ok": True, "message": f"Effort set to {label}.",
                "thinking_budget": display,
            }).encode())
        return [flowfile]

    # ── /fast ──
    if action == "set_fast":
        conv_id = body.get("conversation_id", "")
        enabled = body.get("enabled", True)
        model = body.get("model", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        if not enabled:
            store.set_extra(conv_id, "fast_mode", None, user_id=user_id)
            flowfile.set_content(json.dumps({
                "ok": True, "message": "Fast mode disabled. Using normal model.",
            }).encode())
        else:
            # Model can be explicit, expression, or default to ${fast_model}
            fast_val = model or "${fast_model}"
            store.set_extra(conv_id, "fast_mode", fast_val, user_id=user_id)
            from core.expression import resolve_value
            display = resolve_value(fast_val, owner=user_id,
                                    conversation_id=conv_id) or fast_val
            if not display or display == fast_val and fast_val.startswith("$"):
                flowfile.set_content(json.dumps({
                    "ok": True,
                    "message": "Fast mode enabled but no fast_model configured. "
                               "Set it with: /add-variable fast_model <model_name>",
                }).encode())
            else:
                flowfile.set_content(json.dumps({
                    "ok": True, "message": f"Fast mode enabled: {display}",
                    "model": display,
                }).encode())
        return [flowfile]

    # ── /plan mode ──
    if action == "set_plan_mode":
        conv_id = body.get("conversation_id", "")
        enabled = body.get("enabled", True)
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        store.set_extra(conv_id, "plan_mode", enabled, user_id=user_id)
        flowfile.set_content(json.dumps({
            "ok": True,
            "message": f"Plan mode {'enabled' if enabled else 'disabled'}. "
                       + ("Agent will propose plans before executing." if enabled
                          else "Agent will execute tools directly."),
        }).encode())
        return [flowfile]

    if action == "get_plan_mode":
        conv_id = body.get("conversation_id", "")
        enabled = store.get_extra(conv_id, "plan_mode") if conv_id else False
        flowfile.set_content(json.dumps({
            "plan_mode": bool(enabled),
            "message": f"Plan mode is {'enabled' if enabled else 'disabled'}.",
        }).encode())
        return [flowfile]

    # ── /fork ──
    if action == "fork_conversation":
        conv_id = body.get("conversation_id", "")
        fork_name = body.get("name", "").strip()
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        # Clone on disk (git clone of the conversation directory): the
        # transcript and contexts are copied as files, never loaded.
        if not store.readable_by(conv_id, user_id):
            flowfile.set_content(json.dumps({"error": "Source conversation not found"}).encode())
            return [flowfile]
        try:
            new_id = store.fork(conv_id, user_id)
        except (ValueError, RuntimeError) as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}).encode())
            flowfile.set_attribute("http.response.status", "409")
            return [flowfile]
        # A cancel checkpoint belongs to the source's in-flight turns.
        for key in list((store.get_extras(new_id, user_id=user_id) or {}).keys()):
            if key.startswith("cancel_checkpoint:"):
                store.set_extra(new_id, key, None, user_id=user_id)
        # Set fork name via extra
        if fork_name:
            store.set_extra(new_id, "title", fork_name, user_id=user_id)
        else:
            src_title = (store.get_extra(conv_id, "title", user_id=user_id)
                         or conv_id[:8])
            store.set_extra(new_id, "title",
                            f"Fork of {src_title}", user_id=user_id)
        flowfile.set_content(json.dumps({
            "ok": True,
            "conversation_id": new_id,
            "message": f"Conversation forked → {new_id[:12]}",
            "source": conv_id,
        }).encode())
        return [flowfile]

    # ── /doctor ──
    if action == "doctor":
        checks = []
        # Check LLM services
        try:
            from core.service_registry import ServiceRegistry
            greg = ServiceRegistry.get_instance()
            for sid, sdef in greg.get_all("global", "").items():
                if getattr(sdef, "service_type", "") in ("llm", "openai_llm"):
                    svc = greg.get_live_instance("global", "", sid)
                    if svc and hasattr(svc, "get_client"):
                        svc.get_client()
                        checks.append({
                            "component": f"LLM: {sid}",
                            "status": "ok",
                            "detail": f"provider={getattr(svc, 'provider', '?')}, "
                                      f"model={getattr(svc, 'default_model', '?')}",
                        })
                    else:
                        checks.append({
                            "component": f"LLM: {sid}",
                            "status": "error",
                            "detail": "Service not live or no get_client()",
                        })
        except Exception as e:
            checks.append({"component": "LLM Services", "status": "error",
                           "detail": str(e)})
        # Check FileStore
        try:
            from core.file_store import FileStore
            fs = FileStore.instance()
            checks.append({"component": "FileStore", "status": "ok",
                           "detail": f"path={getattr(fs, '_base_dir', '?')}"})
        except Exception as e:
            checks.append({"component": "FileStore", "status": "error",
                           "detail": str(e)})
        # Check agents
        try:
            from core.resource_store import ResourceStore
            rs = ResourceStore.instance()
            agents = rs.list_all("agent", user_id)
            checks.append({"component": "Agents", "status": "ok",
                           "detail": f"{len(agents)} defined: "
                                     f"{', '.join(a['name'] for a in agents[:5])}"})
        except Exception as e:
            checks.append({"component": "Agents", "status": "error",
                           "detail": str(e)})
        # Check ConversationStore
        try:
            convs = store.list_conversations(user_id=user_id)
            checks.append({"component": "Conversations", "status": "ok",
                           "detail": f"{len(convs)} conversations"})
        except Exception as e:
            checks.append({"component": "Conversations", "status": "error",
                           "detail": str(e)})
        # Format output
        lines = ["## System Diagnostics\n"]
        for c in checks:
            icon = "✅" if c["status"] == "ok" else "❌"
            lines.append(f"{icon} **{c['component']}**: {c['detail']}")
        flowfile.set_content(json.dumps({
            "ok": True, "checks": checks,
            "message": "\n".join(lines),
        }).encode())
        return [flowfile]

    # ── /add-dir ──
    if action == "add_dir":
        path = body.get("path", "").strip()
        if not path:
            flowfile.set_content(json.dumps({"error": "Missing path"}).encode())
            return [flowfile]
        # Create filesystem service
        try:
            from core.service_registry import ServiceRegistry
            import os
            greg = ServiceRegistry.get_instance()
            # Generate name from path
            name = os.path.basename(path.rstrip("/\\")) or "workspace"
            name = f"fs_{name}"
            # Check if already exists
            existing = greg.get_definition("global", "", name)
            if existing:
                flowfile.set_content(json.dumps({
                    "ok": True,
                    "message": f"Service '{name}' already exists for that path.",
                }).encode())
                return [flowfile]
            from services.filesystem_service import RelayService
            greg.register_definition(name, RelayService, {
                "root_path": path,
                "read_only": False,
            })
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Filesystem service '{name}' created for {path}",
                "service_name": name,
            }).encode())
        except Exception as e:
            flowfile.set_content(json.dumps({
                "error": f"Failed to create filesystem service: {e}",
            }).encode())
        return [flowfile]

    # ── /stats ──
    if action == "stats":
        conv_id = body.get("conversation_id", "")
        # Aggregate token usage from conversation messages
        lines = ["## Session Statistics\n"]
        try:
            # Per-agent usage from conversation source metadata
            agent_stats = {}  # agent -> {tokens_in, tokens_out, calls, models}
            message_total = 0
            # Bounded windows: aggregates only, the conversation is never
            # held in memory.
            windows = (store.iter_display_windows(conv_id)
                       if conv_id and store.readable_by(conv_id, user_id) else ())
            for m in (m for _start, window in windows for m in window):
                message_total += 1
                src = m.get("source") if isinstance(m, dict) else getattr(m, "source", None)
                if not src or not isinstance(src, dict):
                    continue
                name = src.get("name", "")
                if not name or src.get("type") != "agent":
                    continue
                s = agent_stats.setdefault(name, {
                    "tokens_in": 0, "tokens_out": 0, "calls": 0, "models": set()})
                s["tokens_in"] += src.get("tokens_in", 0) or 0
                s["tokens_out"] += src.get("tokens_out", 0) or 0
                s["calls"] += 1
                model = src.get("model", "")
                if model:
                    s["models"].add(model)

            if agent_stats:
                total_in = sum(s["tokens_in"] for s in agent_stats.values())
                total_out = sum(s["tokens_out"] for s in agent_stats.values())
                lines.append(f"**Total**: {total_in:,} in / {total_out:,} out\n")
                for name, s in sorted(agent_stats.items(), key=lambda x: -x[1]["tokens_out"]):
                    models = ", ".join(sorted(s["models"])) if s["models"] else "?"
                    lines.append(
                        f"  **{name}** ({models}): "
                        f"{s['tokens_in']:,} in / {s['tokens_out']:,} out "
                        f"({s['calls']} messages)")
            else:
                lines.append("No agent activity recorded in this conversation.")

            # Conversation count
            all_convs = store.list_conversations(user_id=user_id)
            lines.append(f"\n**Conversations**: {len(all_convs)}")
            lines.append(f"**Messages in current**: {message_total}")

        except Exception as e:
            lines.append(f"Error collecting stats: {e}")

        flowfile.set_content(json.dumps({
            "ok": True, "message": "\n".join(lines),
        }).encode())
        return [flowfile]

    # ── /pr-comments ──
    if action == "pr_comments":
        pr = body.get("pr", "").strip()
        conv_id = body.get("conversation_id", "")
        # Build command for the agent to run via relay
        if pr:
            cmd = f"gh pr view {pr} --comments --json comments"
        else:
            cmd = "gh pr view --comments --json comments"
        flowfile.set_content(json.dumps({
            "ok": True,
            "message": f"Fetching PR comments... Run this via relay:\n```\n{cmd}\n```\n\n"
                       f"Or ask your agent: \"show me the PR comments\"",
            "relay_command": cmd,
        }).encode())
        return [flowfile]

    # ── /security-review ──
    if action == "security_review":
        conv_id = body.get("conversation_id", "")
        flowfile.set_content(json.dumps({
            "ok": True,
            "message": "Starting security review...",
            "_inject_message": (
                "[System: SECURITY REVIEW MODE]\n"
                "Run `git diff` to see pending changes, then analyze them for:\n"
                "1. Injection vulnerabilities (SQL, XSS, command injection)\n"
                "2. Authentication/authorization issues\n"
                "3. Sensitive data exposure (secrets, tokens, PII)\n"
                "4. Input validation gaps\n"
                "5. Dependency vulnerabilities\n\n"
                "Report findings with severity (critical/high/medium/low) and fix suggestions."
            ),
        }).encode())
        return [flowfile]

    # ── /insights ──
    if action == "insights":
        conv_id = body.get("conversation_id", "")
        flowfile.set_content(json.dumps({
            "ok": True,
            "message": "Generating session insights...",
            "_inject_message": (
                "[System: SESSION INSIGHTS]\n"
                "Analyze the conversation history and provide insights:\n"
                "1. What were the main topics/tasks worked on?\n"
                "2. Were there recurring friction points or repeated errors?\n"
                "3. Which tools were used most? Any underutilized tools?\n"
                "4. What patterns emerged in the workflow?\n"
                "5. Suggestions for improving productivity in future sessions.\n\n"
                "Be concise — 5-10 bullet points max."
            ),
        }).encode())
        return [flowfile]

    # ── /relay ──
    if action == "relay_reconnect":
        conv_id = (
            body.get("conversation_id", "")
            or flowfile.get_attribute("http.conversation_id")
            or ""
        )
        relay_id = body.get("relay_id", "").strip()
        if not conv_id or not relay_id:
            flowfile.set_content(json.dumps({
                "error": "conversation_id and relay_id are required",
            }).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]

        from core.service_registry import ServiceRegistry

        registry = ServiceRegistry.get_instance()
        definition = registry.resolve_definition(
            relay_id, user_id=user_id, conv_id=conv_id)
        if definition is None or definition.service_type != "relay":
            flowfile.set_content(json.dumps({
                "error": f"Relay '{relay_id}' not found",
            }).encode())
            flowfile.set_attribute("http.response.status", "404")
            return [flowfile]
        if not (definition.config or {}).get("server_managed"):
            flowfile.set_content(json.dumps({
                "error": (
                    f"Relay '{relay_id}' is not a managed server relay; "
                    "reconnect it from Relay Desktop"
                ),
            }).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        # A server-local relay is enrolled as a physical relay by the server
        # itself: this conversation's MyWorkspace carries
        # server_physical_id='MyWorkspace'. Refusing it there sent the user to
        # Server relays settings for a relay the server runs and spawns, and
        # restarting that managed relay is exactly the right action. Only a
        # relay whose client runs elsewhere keeps the refusal.
        if (definition.config.get("server_physical_id")
                and not definition.config.get("server_local_exec")):
            flowfile.set_content(json.dumps({
                "error": "Reconnect the physical relay from Server relays settings",
            }).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        roles = flowfile.get_attribute("http.auth.roles") or ""
        if definition.scope == "global" and "admin" not in roles:
            flowfile.set_content(json.dumps({
                "error": "Admin role required to reconnect a global relay",
            }).encode())
            flowfile.set_attribute("http.response.status", "403")
            return [flowfile]

        service = registry.get_live_instance_cached(
            definition.scope, definition.scope_id, relay_id)
        if service is None:
            try:
                service = registry.get_live_instance(
                    definition.scope, definition.scope_id, relay_id)
            except Exception as exc:
                flowfile.set_content(json.dumps({
                    "error": f"Could not start relay '{relay_id}': {exc}",
                }).encode())
                flowfile.set_attribute("http.response.status", "500")
                return [flowfile]
        if service is None or not hasattr(service, "restart_managed_relay"):
            flowfile.set_content(json.dumps({
                "error": f"Managed server relay '{relay_id}' is unavailable",
            }).encode())
            flowfile.set_attribute("http.response.status", "503")
            return [flowfile]
        try:
            service.restart_managed_relay()
        except Exception as exc:
            flowfile.set_content(json.dumps({
                "error": f"Could not reconnect relay '{relay_id}': {exc}",
            }).encode())
            flowfile.set_attribute("http.response.status", "500")
            return [flowfile]

        flowfile.set_content(json.dumps({
            "ok": True,
            "reconnecting": True,
            "relay_id": relay_id,
            "message": f"Relay '{relay_id}' is reconnecting.",
        }).encode())
        return [flowfile]

    if action == "relay_status":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "No conversation"}).encode())
            return [flowfile]
        from core.relay_bindings import get_linked_all, get_default
        linked = get_linked_all(conv_id)
        default = get_default(conv_id)
        if not linked:
            flowfile.set_content(json.dumps({
                "message": "No relays linked to this conversation.\nUse `/relay link <id>` or `/relay list` to see available relays.",
            }).encode())
        else:
            from core.service_registry import ServiceRegistry
            _greg = ServiceRegistry.get_instance()
            lines = []
            for rid in linked:
                tag = " ★ (default)" if rid == default else ""
                _svc = _greg.resolve(rid, user_id=user_id, conv_id=conv_id)
                _ri = getattr(_svc, '_relay_info', {}) or {} if _svc else {}
                line = f"- `{rid}`{tag}"
                if _ri.get('root'):
                    line += f"\n  docker: `{_ri['root']}`"
                if _ri.get('host_root'):
                    line += f"\n  local: `{_ri['host_root']}`"
                lines.append(line)
            flowfile.set_content(json.dumps({
                "message": "## Linked Relays\n" + "\n".join(lines),
            }).encode())
        return [flowfile]

    if action == "relay_list_available":
        conv_id = (body.get("conversation_id", "")
                   or flowfile.get_attribute("http.conversation_id") or "")
        from core.relay_bindings import get_linked_all, list_available_relays
        relays = list_available_relays(user_id=user_id, conv_id=conv_id)
        linked_ids = set(get_linked_all(conv_id)) if conv_id else set()
        for relay in relays:
            relay["linked"] = relay.get("relay_id") in linked_ids
        if not relays:
            flowfile.set_content(json.dumps({
                "relays": [],
                "message": "No relay services found.",
            }).encode())
        else:
            lines = []
            for r in relays:
                status = "\u2705" if r.get("connected") else "\u274c"
                line = f"- `{r['relay_id']}` {status}"
                if r.get('root'):
                    line += f"\n  docker: `{r['root']}`"
                if r.get('host_root'):
                    line += f"\n  local: `{r['host_root']}`"
                lines.append(line)
            flowfile.set_content(json.dumps({
                "relays": relays,
                "message": "## Available Relays\n" + "\n".join(lines),
            }).encode())
        return [flowfile]

    if action in ("remote_fs_status", "remote_fs_list_available"):
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "No conversation"}).encode())
            return [flowfile]
        from core.remote_fs_bindings import summary
        data = summary(user_id, conv_id)
        if action == "remote_fs_list_available":
            lines = []
            for item in data.get("available", []):
                lines.append(
                    f"- `{item['service_id']}` ({item['service_type']}, {item['scope']}) "
                    f"→ `{item['mount_path']}`")
            msg = "## Mountable Filesystems\n" + ("\n".join(lines) if lines else "No mountable user/conversation filesystem services found.")
        else:
            lines = []
            for item in data.get("linked", []):
                lines.append(
                    f"- `{item['service_id']}` ({item.get('service_type', '?')}, {item.get('scope', '?')}) "
                    f"→ `{item.get('mount_path', '')}`")
            warning = (
                "Linked filesystems are mounted inside every relay linked to this conversation. "
                "Those relays receive the credentials required by rclone. Global filesystem "
                "services cannot be mounted into relays."
            )
            msg = "## Remote Filesystem Mounts\n" + ("\n".join(lines) if lines else "No remote filesystems linked.")
            msg += "\n\n" + warning
        flowfile.set_content(json.dumps({**data, "message": msg}, ensure_ascii=False).encode())
        return [flowfile]

    if action == "remote_fs_link":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "No conversation"}).encode())
            return [flowfile]
        service_id = body.get("service_id", "").strip()
        scope = body.get("scope", "").strip()
        if not service_id:
            flowfile.set_content(json.dumps({
                "error": "Usage: /remote-fs link <service_id> [user|conv]",
            }).encode())
            return [flowfile]
        try:
            from core.remote_fs_bindings import link_filesystem, summary
            linked = link_filesystem(conv_id, user_id, service_id, scope=scope)
            data = summary(user_id, conv_id)
            warning = (
                f"Filesystem `{service_id}` will be mounted in every linked relay at "
                f"`{linked['mount_path']}`. The relay receives the credentials needed by rclone."
            )
            flowfile.set_content(json.dumps({
                "ok": True,
                "linked": linked,
                "remote_filesystems": data,
                "message": warning,
            }, ensure_ascii=False).encode())
        except Exception as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}, ensure_ascii=False).encode())
        return [flowfile]

    if action == "remote_fs_unlink":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "No conversation"}).encode())
            return [flowfile]
        service_id = body.get("service_id", "").strip()
        if not service_id:
            flowfile.set_content(json.dumps({
                "error": "Usage: /remote-fs unlink <service_id>",
            }).encode())
            return [flowfile]
        from core.remote_fs_bindings import summary, unlink_filesystem
        removed = unlink_filesystem(conv_id, user_id, service_id)
        flowfile.set_content(json.dumps({
            "ok": True,
            "removed": removed,
            "remote_filesystems": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "linked_services_list":
        conv_id = str(body.get("conversation_id") or "")
        if not conv_id:
            flowfile.set_content(json.dumps(
                {"error": "Missing conversation_id"}).encode())
            return [flowfile]
        from core.linked_service_bindings import summary
        flowfile.set_content(json.dumps(
            summary(user_id, conv_id), ensure_ascii=False).encode())
        return [flowfile]

    if action == "linked_service_link":
        conv_id = str(body.get("conversation_id") or "")
        role = str(body.get("role") or "")
        kind = str(body.get("kind") or "")
        if not conv_id or not role or not kind:
            flowfile.set_content(json.dumps({
                "error": "Missing conversation_id, role, or kind",
            }).encode())
            return [flowfile]
        binding = {"kind": kind}
        if kind == "service":
            binding.update({
                "scope": str(body.get("scope") or ""),
                "service_id": str(body.get("service_id") or ""),
            })
        elif kind == "agent":
            binding["instance_name"] = str(body.get("instance_name") or "")
        from core.linked_service_bindings import set_binding, summary
        try:
            set_binding(role, conv_id, binding, user_id=user_id)
        except ValueError as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}).encode())
            return [flowfile]
        flowfile.set_content(json.dumps({
            "ok": True, "linked_services": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "linked_service_unlink":
        conv_id = str(body.get("conversation_id") or "")
        role = str(body.get("role") or "")
        if not conv_id or not role:
            flowfile.set_content(json.dumps({
                "error": "Missing conversation_id or role",
            }).encode())
            return [flowfile]
        from core.linked_service_bindings import clear_binding, summary
        try:
            removed = clear_binding(role, conv_id)
        except ValueError as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}).encode())
            return [flowfile]
        flowfile.set_content(json.dumps({
            "ok": True, "removed": removed,
            "linked_services": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "summarizer_list_available":
        conv_id = body.get("conversation_id", "")
        from core.summarizer_bindings import summary
        flowfile.set_content(json.dumps(
            summary(user_id, conv_id), ensure_ascii=False).encode())
        return [flowfile]

    if action == "summarizer_link":
        conv_id = body.get("conversation_id", "")
        scope = body.get("scope", "")
        service_id = body.get("service_id", "").strip()
        if not conv_id or not scope or not service_id:
            flowfile.set_content(json.dumps({
                "error": "Missing conversation_id, scope, or service_id",
            }).encode())
            return [flowfile]
        from core.summarizer_bindings import list_available, set_binding, summary
        available = list_available(user_id, conv_id)
        if not any(s.get("scope") == scope and s.get("service_id") == service_id
                   for s in available):
            flowfile.set_content(json.dumps({
                "error": f"Summarizer service '{service_id}' is not available in scope '{scope}'.",
            }).encode())
            return [flowfile]
        set_binding(conv_id, scope, service_id)
        flowfile.set_content(json.dumps({
            "ok": True,
            "summarizer": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "summarizer_unlink":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        from core.summarizer_bindings import clear_binding, summary
        removed = clear_binding(conv_id)
        flowfile.set_content(json.dumps({
            "ok": True,
            "removed": removed,
            "summarizer": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "gating_list_available":
        conv_id = body.get("conversation_id", "")
        from core.gating_bindings import summary
        flowfile.set_content(json.dumps(
            summary(user_id, conv_id, str(body.get("agent_name") or "")),
            ensure_ascii=False).encode())
        return [flowfile]

    if action == "gating_link":
        conv_id = body.get("conversation_id", "")
        scope = str(body.get("scope", "") or "")
        service_id = str(body.get("service_id", "") or "").strip()
        if not conv_id or not scope or not service_id:
            flowfile.set_content(json.dumps({
                "error": "Missing conversation_id, scope, or service_id",
            }).encode())
            return [flowfile]
        from core.gating_bindings import set_binding, summary, validate_binding
        try:
            validate_binding(scope, service_id, user_id, conv_id)
            set_binding(conv_id, scope, service_id)
        except ValueError as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}).encode())
            return [flowfile]
        flowfile.set_content(json.dumps({
            "ok": True, "gating": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "gating_decisions":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        from core.tool_authorization import list_decisions
        try:
            limit = max(1, min(200, int(body.get("limit") or 50)))
        except (TypeError, ValueError):
            limit = 50
        flowfile.set_content(json.dumps({
            "decisions": list_decisions(conv_id, limit),
        }, ensure_ascii=False, default=str).encode())
        return [flowfile]

    if action == "gating_unlink":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        from core.gating_bindings import clear_binding, summary
        removed = clear_binding(conv_id)
        flowfile.set_content(json.dumps({
            "ok": True, "removed": removed, "gating": summary(user_id, conv_id),
        }, ensure_ascii=False).encode())
        return [flowfile]

    if action == "relay_link":
        conv_id = body.get("conversation_id", "")
        relay_id = body.get("relay_id", "").strip()
        agent = body.get("agent", "").strip()
        if not conv_id or not relay_id:
            flowfile.set_content(json.dumps({"error": "Usage: /relay link <relay_id> [agent]"}).encode())
            return [flowfile]
        from core.relay_bindings import link_relay
        try:
            added = link_relay(conv_id, relay_id, agent=agent, user_id=user_id)
        except ValueError as exc:
            flowfile.set_content(json.dumps({"error": str(exc)}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        scope = f"agent `{agent}`" if agent else "conversation"
        if added:
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Relay `{relay_id}` linked to {scope}.",
            }).encode())
        else:
            flowfile.set_content(json.dumps({
                "message": f"Relay `{relay_id}` is already linked to {scope}.",
            }).encode())
        return [flowfile]

    if action == "relay_unlink":
        conv_id = body.get("conversation_id", "")
        relay_id = body.get("relay_id", "").strip()
        agent = body.get("agent", "").strip()
        if not conv_id or not relay_id:
            flowfile.set_content(json.dumps({"error": "Usage: /relay unlink <relay_id> [agent]"}).encode())
            return [flowfile]
        from core.relay_bindings import unlink_relay
        removed = unlink_relay(conv_id, relay_id, agent=agent)
        scope = f"agent `{agent}`" if agent else "conversation"
        if removed:
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Relay `{relay_id}` unlinked from {scope}.",
            }).encode())
        else:
            flowfile.set_content(json.dumps({
                "message": f"Relay `{relay_id}` was not linked to {scope}.",
            }).encode())
        return [flowfile]

    if action == "relay_default":
        conv_id = body.get("conversation_id", "")
        relay_id = body.get("relay_id", "").strip()
        agent = body.get("agent", "").strip()
        if not conv_id or not relay_id:
            flowfile.set_content(json.dumps({"error": "Usage: /relay default <relay_id> [agent]"}).encode())
            return [flowfile]
        from core.relay_bindings import set_default_relay
        ok = set_default_relay(conv_id, relay_id, agent=agent)
        scope = f"agent `{agent}`" if agent else "conversation"
        if ok:
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Default relay for {scope} set to `{relay_id}`.",
            }).encode())
        else:
            flowfile.set_content(json.dumps({
                "error": f"Relay `{relay_id}` is not linked. Link it first with `/relay link {relay_id}`.",
            }).encode())
        return [flowfile]

    if action == "relay_set_local":
        conv_id = body.get("conversation_id", "")
        relay_id = body.get("relay_id", "").strip()
        agent = body.get("agent", "").strip()
        local_val = body.get("local", False)
        if not conv_id or not relay_id:
            flowfile.set_content(json.dumps({"error": "Usage: /relay local <relay_id> true|false [@agent]"}).encode())
            return [flowfile]
        from core.relay_bindings import set_default_local
        set_default_local(conv_id, relay_id, bool(local_val), agent=agent)
        scope = f"agent `{agent}`" if agent else "conversation"
        flowfile.set_content(json.dumps({
            "ok": True,
            "message": f"Relay `{relay_id}` default local={local_val} for {scope}.",
        }).encode())
        return [flowfile]

    # ── /feedback ──
    if action == "feedback":
        report = body.get("report", "").strip()
        if not report:
            flowfile.set_content(json.dumps({
                "message": "To report an issue:\n"
                           "  /feedback <description of the issue>\n\n"
                           "Or open an issue directly at the project's issue tracker.",
            }).encode())
        else:
            # Store feedback as a notification
            logger.info(f"[feedback] from {user_id}: {report}")
            flowfile.set_content(json.dumps({
                "ok": True,
                "message": f"Thank you for your feedback! Logged for review.\n\n> {report[:200]}",
            }).encode())
        return [flowfile]

    return None
