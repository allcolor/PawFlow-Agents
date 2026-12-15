"""AgentLoopTask actions — conversation"""

import json
import logging
import os
import tempfile

from tasks.ai.actions._conv_base import (
    _UNHANDLED,
    _storage_user,
)

logger = logging.getLogger(__name__)


def _write_export(store, conv_id: str, fmt: str, out) -> None:
    """Write the export of ``conv_id`` to the text stream ``out``.

    Streamed window by window: one bounded window of messages is in memory,
    never the conversation.
    """
    if fmt == "json":
        out.write("[")
        first = True
    else:
        out.write(f"# Conversation {conv_id[:8]}\n\n")
    for _start, window in store.iter_display_windows(conv_id):
        for m in window:
            if isinstance(m, dict):
                role = m.get("role") or ""
                source = m.get("source")
                content = m.get("content", "")
            else:
                role = m.role or ""
                source = getattr(m, "source", None)
                content = m.content
            if fmt == "json":
                item = json.dumps({"role": role, "content": content,
                                   "source": source},
                                  indent=2, ensure_ascii=False)
                out.write(("\n" if first else ",\n") + item)
                first = False
                continue
            label = role.upper()
            if source and isinstance(source, dict) and source.get("name"):
                label = f"{label} ({source['name']})"
            if not isinstance(content, str):
                content = str(content)
            out.write(f"## {label}\n\n{content}\n\n")
    if fmt == "json":
        out.write("\n]")


def _handle_conv_ops(self, action, body, store, user_id, flowfile):
    """Conversation actions cluster: _conv_ops. Returns result or _UNHANDLED."""
    if action == "export":
        fmt = body.get("format", "markdown")
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "No conversation to export"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        # Read from the owner's directory, but file the export under the
        # requester: it is their download.
        owner = _storage_user(store, conv_id, user_id)
        if (not store.readable_by(conv_id, owner)
                or not store.message_count(conv_id)):
            flowfile.set_content(json.dumps({"error": "Conversation not found or empty"}).encode())
            flowfile.set_attribute("http.response.status", "404")
            return [flowfile]

        filename = (f"conversation_{conv_id[:8]}.json" if fmt == "json"
                    else f"conversation_{conv_id[:8]}.md")
        from core.file_store import FileStore
        mime = "application/json" if fmt == "json" else "text/markdown"
        # Streamed to a temp file, then copied into the FileStore in chunks.
        fd, tmp_path = tempfile.mkstemp(prefix="pf-export-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                _write_export(store, conv_id, fmt, out)
            fid = FileStore.instance().store_file(
                filename, tmp_path, mime,
                user_id=user_id, conversation_id=conv_id)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        flowfile.set_content(json.dumps({
            "ok": True,
            "url": f"/files/{fid}/{filename}",
            "filename": filename,
            "format": fmt,
        }).encode())
        return [flowfile]

    # Filesystem explorer actions

    if action == "clear":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        if not store.readable_by(conv_id, _storage_user(store, conv_id, user_id)):
            flowfile.set_content(json.dumps({"error": "Conversation not found"}).encode())
            flowfile.set_attribute("http.response.status", "404")
            return [flowfile]

        def _do_clear():
            # Only system rows are kept: collect them window by window.
            system_rows = [
                m for _start, window in store.iter_display_windows(conv_id)
                for m in window
                if isinstance(m, dict) and m.get("role") == "system"
            ]
            system_msgs = self._deserialize_messages(
                system_rows, conversation_id=conv_id)
            serialized_ctx = self._serialize_messages(system_msgs)
            # Clear shared context
            store.save_agent_context(conv_id, "", serialized_ctx)
            # Clear all agent-specific contexts
            agent_ctxs = store.list_agent_contexts(conv_id)
            count = 0
            for agent_name in agent_ctxs:
                if agent_name == "*":
                    continue
                store.save_agent_context(conv_id, agent_name, serialized_ctx)
                count += 1
            return {"cleared": True, "agents_reset": count + 1}

        return self._run_bg_context_op(conv_id, "clear", _do_clear, flowfile)

    if action == "clear_store":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        from core.file_store import FileStore
        fs = FileStore.instance()
        scope = body.get("scope", "")
        agent_name = body.get("agent_name", "")
        if agent_name:
            # Delete tool results for a specific agent
            count = fs.delete_by(category="tool_result",
                                 conversation_id=conv_id, agent_name=agent_name)
            flowfile.set_content(json.dumps({
                "deleted": count, "scope": f"agent:{agent_name}",
            }).encode())
        elif scope == "all_agents":
            # Delete all tool results for all agents in this conversation
            count = fs.delete_by(category="tool_result", conversation_id=conv_id)
            flowfile.set_content(json.dumps({
                "deleted": count, "scope": "all_agents",
            }).encode())
        else:
            # Delete ALL filestore files for this conversation
            count = fs.delete_by(conversation_id=conv_id)
            flowfile.set_content(json.dumps({
                "deleted": count, "scope": "conversation",
            }).encode())
        return [flowfile]

    if action == "loop_start":
        conv_id = body.get("conversation_id", "")
        interval = body.get("interval_seconds", 600)
        prompt = body.get("prompt", "")
        if not conv_id or not prompt:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or prompt"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        from core.poll_scheduler import PollScheduler
        interval_max = int(body.get("interval_max_seconds") or 0)
        key = PollScheduler.instance().schedule_loop(
            conv_id, interval, prompt=prompt, user_id=user_id,
            interval_max_seconds=interval_max)
        result = {"started": True, "key": key, "interval": interval, "prompt": prompt}
        if interval_max > interval:
            result["interval_max"] = interval_max
        flowfile.set_content(json.dumps(result).encode())
        return [flowfile]

    if action == "loop_stop":
        key = body.get("key", "")
        if not key:
            flowfile.set_content(json.dumps({"error": "Missing key"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        # Keyed by loop, not by conversation, so the dispatcher table cannot
        # gate it: resolve the loop's conversation and require write on it.
        # A loop spends the owner's budget on every tick.
        from core.poll_scheduler import PollScheduler
        _sched = PollScheduler.instance()
        _loop_cid = ""
        for _entry in _sched.list_loops():
            if _entry.get("key") == key:
                _loop_cid = str(_entry.get("conversation_id") or "")
                break
        if _loop_cid:
            from core.conversation_access import (
                ConversationAccessError, require_write,
            )
            try:
                require_write(_loop_cid, user_id, store=store)
            except ConversationAccessError:
                flowfile.set_content(json.dumps({
                    "error": "Conversation not found"}).encode())
                flowfile.set_attribute("http.response.status", "404")
                return [flowfile]
        ok = _sched.cancel(key)
        flowfile.set_content(json.dumps({"stopped": ok, "key": key}).encode())
        return [flowfile]

    if action == "loop_list":
        conv_id = body.get("conversation_id", "")
        # Without a conversation the scheduler lists every user's loops.
        # The dispatcher only gates the id that is present, so require one.
        if not conv_id:
            flowfile.set_content(json.dumps({
                "error": "Missing conversation_id"}).encode())
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        from core.poll_scheduler import PollScheduler
        loops = PollScheduler.instance().list_loops(conv_id)
        flowfile.set_content(json.dumps({"loops": loops}).encode())
        return [flowfile]

    # ── Git versioning ─────────────────────────────────────────────

    if action == "conv_git_log":
        conv_id = body.get("conversation_id", "")
        limit = int(body.get("limit", 30))
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        commits = store.git_log(conv_id, limit=limit)
        tags = store.git_list_tags(conv_id)
        tag_by_commit = {t["commit"]: t["name"] for t in tags}
        for c in commits:
            c["tag"] = tag_by_commit.get(c["hash"][:7], "")
        flowfile.set_content(json.dumps({
            "commits": commits,
            "branch": store.git_current_branch(conv_id),
        }).encode())
        return [flowfile]

    if action == "conv_fork":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        try:
            new_cid = store.fork(conv_id, user_id)
            flowfile.set_content(json.dumps({
                "ok": True, "conversation_id": new_cid, "source": conv_id,
            }).encode())
        except (RuntimeError, ValueError) as e:
            flowfile.set_content(json.dumps({"error": str(e)}).encode())
        return [flowfile]

    if action == "conv_branch":
        conv_id = body.get("conversation_id", "")
        branch_name = body.get("branch_name", "").strip()
        if not conv_id or not branch_name:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or branch_name"}).encode())
            return [flowfile]
        try:
            ok = store.git_branch(conv_id, branch_name)
            flowfile.set_content(json.dumps({
                "ok": ok, "branch": branch_name,
            }).encode())
        except RuntimeError as e:
            flowfile.set_content(json.dumps({"error": str(e)}).encode())
        return [flowfile]

    if action == "conv_switch_branch":
        conv_id = body.get("conversation_id", "")
        branch_name = body.get("branch_name", "").strip()
        if not conv_id or not branch_name:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or branch_name"}).encode())
            return [flowfile]
        try:
            ok = store.git_switch(conv_id, branch_name)
            flowfile.set_content(json.dumps({"ok": ok, "branch": branch_name}).encode())
        except RuntimeError as e:
            flowfile.set_content(json.dumps({"error": str(e)}).encode())
        return [flowfile]

    if action == "conv_list_branches":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        branches = store.git_list_branches(conv_id)
        flowfile.set_content(json.dumps({
            "branches": branches,
            "current": store.git_current_branch(conv_id),
        }).encode())
        return [flowfile]

    if action == "conv_delete_branch":
        conv_id = body.get("conversation_id", "")
        branch_name = body.get("branch_name", "").strip()
        if not conv_id or not branch_name:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or branch_name"}).encode())
            return [flowfile]
        try:
            ok = store.git_delete_branch(conv_id, branch_name)
            flowfile.set_content(json.dumps({"ok": ok}).encode())
        except ValueError as e:
            flowfile.set_content(json.dumps({"error": str(e)}).encode())
        return [flowfile]

    if action == "conv_rollback":
        conv_id = body.get("conversation_id", "")
        commit_hash = body.get("commit_hash", "").strip()
        rewind_files = body.get("rewind_files", False)
        if not conv_id or not commit_hash:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or commit_hash"}).encode())
            return [flowfile]
        try:
            store._require_idle(conv_id)
        except RuntimeError as e:
            flowfile.set_content(json.dumps({"error": str(e)}).encode())
            return [flowfile]
        ok = store.git_rollback(conv_id, commit_hash)
        result = {"ok": ok, "commit": commit_hash}
        if rewind_files:
            from core.checkpoint import CheckpointManager
            checkpoints = CheckpointManager.list_checkpoints(conv_id)
            # Find closest checkpoint by git commit timestamp
            commit_log = store.git_log(conv_id, limit=100)
            target_ts = 0
            for c in commit_log:
                if c["hash"].startswith(commit_hash):
                    target_ts = c["timestamp"]
                    break
            target_cp = None
            for cp in checkpoints:
                if cp.get("timestamp", 0) <= target_ts:
                    target_cp = cp
            if target_cp:
                def _svc_resolver(svc_id):
                    try:
                        from core.service_registry import ServiceRegistry
                        return ServiceRegistry.get_instance().resolve(
                            svc_id, user_id=user_id, conv_id=conv_id)
                    except Exception:
                        return self._find_filesystem_service(user_id, conv_id) if hasattr(self, '_find_filesystem_service') else None
                file_result = CheckpointManager.rewind_files(
                    conv_id, target_cp["id"], service_resolver=_svc_resolver)
                result["files"] = file_result
            else:
                result["files"] = {"error": "No matching checkpoint found for file rewind"}
        flowfile.set_content(json.dumps(result).encode())
        return [flowfile]

    return _UNHANDLED
