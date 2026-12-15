"""AgentLoopTask actions — conversation"""

import json
import logging
import os
import tempfile
import time

from tasks.ai.actions._conv_base import (
    _UNHANDLED,
    _storage_user,
    _write_filestore_archive,
)

logger = logging.getLogger(__name__)


def _store_temp_export(write, filename: str, mime: str, *, binary: bool,
                       user_id: str, conv_id: str) -> str:
    """Run ``write(handle)`` into a temp file and copy it into the FileStore.

    Exports never hold a conversation in memory: they are streamed to disk
    and copied in chunks (FileStore.store_file).
    """
    from core.file_store import FileStore
    fd, tmp_path = tempfile.mkstemp(prefix="pf-export-", suffix=".tmp")
    try:
        if binary:
            os.close(fd)
            write(tmp_path)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                write(out)
        return FileStore.instance().store_file(
            filename, tmp_path, mime, user_id=user_id, conversation_id=conv_id)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _iter_claude_code_lines(messages):
    """Yield Claude Code JSONL lines from a message stream.

    An assistant message absorbs the thinking/tool_call rows that follow it
    (same parent): one pending assistant is held, never the conversation.
    """
    pending = None  # (parent_msg_id, blocks, content)

    def _flush():
        parent, blocks, content = pending
        return json.dumps({"type": "assistant", "message": {
            "role": "assistant", "content": blocks or content}},
            ensure_ascii=False)

    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        content = m.get("content", "")
        if pending is not None:
            child_parent = m.get("parent_message_id", "")
            if (role in ("thinking", "tool_call")
                    and not (child_parent and pending[0]
                             and child_parent != pending[0])):
                if role == "thinking":
                    pending[1].append({"type": "thinking", "thinking": content})
                else:
                    pending[1].append({
                        "type": "tool_use",
                        "id": m.get("tool_call_id", ""),
                        "name": m.get("tool_name") or m.get("name") or "",
                        "input": m.get("arguments", {}) or {},
                    })
                continue
            yield _flush()
            pending = None
        if role == "user":
            yield json.dumps({"type": "human", "message": {"role": "user", "content": content}}, ensure_ascii=False)
        elif role == "assistant":
            blocks = [{"type": "text", "text": content}] if content else []
            pending = (m.get("msg_id", ""), blocks, content)
        elif role == "tool":
            yield json.dumps({"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""), "message": {"role": "user", "content": content}}, ensure_ascii=False)
    if pending is not None:
        yield _flush()


def _handle_conv_tags_export(self, action, body, store, user_id, flowfile):
    """Conversation actions cluster: _conv_tags_export. Returns result or _UNHANDLED."""
    if action == "conv_tag":
        conv_id = body.get("conversation_id", "")
        tag_name = body.get("tag_name", "").strip()
        message = body.get("message", "")
        if not conv_id or not tag_name:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or tag_name"}).encode())
            return [flowfile]
        ok = store.git_tag(conv_id, tag_name, message)
        flowfile.set_content(json.dumps({"ok": ok, "tag": tag_name}).encode())
        return [flowfile]

    if action == "conv_list_tags":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        tags = store.git_list_tags(conv_id)
        flowfile.set_content(json.dumps({"tags": tags}).encode())
        return [flowfile]

    if action == "conv_delete_tag":
        conv_id = body.get("conversation_id", "")
        tag_name = body.get("tag_name", "").strip()
        if not conv_id or not tag_name:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id or tag_name"}).encode())
            return [flowfile]
        ok = store.git_delete_tag(conv_id, tag_name)
        flowfile.set_content(json.dumps({"ok": ok}).encode())
        return [flowfile]

    if action == "conv_export_pawflow":
        conv_id = body.get("conversation_id", "")
        include_filestore = bool(body.get("include_filestore", False))
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        import zipfile
        from pathlib import Path as _Path
        from core.segmented_jsonl import SegmentedJsonl
        conv_dir = store._conv_dir(conv_id)
        if not conv_dir.is_dir():
            flowfile.set_content(json.dumps({"error": "Conversation not found"}).encode())
            return [flowfile]
        manifest = {
            "format": "pawflow-conversation-archive",
            "version": 2,
            "mode": "full",
            "conversation_id": conv_id,
            "exported_at": time.time(),
            "includes": {
                "transcript": True,
                "shared_context": True,
                "agent_contexts": True,
                "buckets": True,
                "extras": True,
                "bindings": (conv_dir / "bindings.json").exists(),
                "filestore": include_filestore,
            },
            "filestore": {"included": False, "count": 0, "bytes": 0},
        }

        def _write_logical_jsonl(zf, written, rel_path: _Path):
            log = SegmentedJsonl(conv_dir / rel_path)
            if not log.exists():
                return
            arcname = str(rel_path)
            # Streamed row by row into the archive member.
            with zf.open(arcname, "w", force_zip64=True) as member:
                for row in log.iter_rows():
                    member.write((json.dumps(row, ensure_ascii=False)
                                  + "\n").encode("utf-8"))
            written.add(arcname)

        def _write_archive(zip_path):
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                _fill_archive(zf)

        def _fill_archive(zf):
            written = set()
            _write_logical_jsonl(zf, written, _Path("transcript.jsonl"))
            _write_logical_jsonl(zf, written, _Path("shared.jsonl"))
            for entry in sorted(conv_dir.iterdir()):
                if entry.is_dir() and entry.name not in (".git", "transcript", "shared", "summaries"):
                    _write_logical_jsonl(
                        zf, written, _Path(entry.name) / "context.jsonl")

            for f in sorted(conv_dir.rglob('*')):
                if not f.is_file() or '.git' in f.parts:
                    continue
                rel = f.relative_to(conv_dir)
                arcname = str(rel)
                if arcname in written:
                    continue
                parts = rel.parts
                if parts and parts[0] in ("filestore",):
                    continue
                if parts and parts[0] in ("transcript", "shared"):
                    continue
                if len(parts) >= 2 and parts[1] == "context":
                    continue
                zf.write(f, arcname)
            if include_filestore:
                manifest["filestore"] = _write_filestore_archive(
                    zf, conv_id, _storage_user(store, conv_id, user_id))
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

        filename = f"conversation_{conv_id[:8]}.pfconv.zip"
        fid = _store_temp_export(
            _write_archive, filename, "application/zip", binary=True,
            user_id=user_id, conv_id=conv_id)
        flowfile.set_content(json.dumps({
            "ok": True, "url": f"/files/{fid}/{filename}", "filename": filename,
            "include_filestore": include_filestore,
            "filestore": manifest.get("filestore", {}),
        }).encode())
        return [flowfile]

    if action == "conv_export_claude_code":
        conv_id = body.get("conversation_id", "")
        if not conv_id:
            flowfile.set_content(json.dumps({"error": "Missing conversation_id"}).encode())
            return [flowfile]
        if (not store.readable_by(conv_id, _storage_user(store, conv_id, user_id))
                or not store.message_count(conv_id)):
            flowfile.set_content(json.dumps({"error": "Conversation empty"}).encode())
            return [flowfile]

        def _write_cc(out):
            messages = (m for _start, window in store.iter_display_windows(conv_id)
                        for m in window)
            for line in _iter_claude_code_lines(messages):
                out.write(line + "\n")

        filename = f"conversation_{conv_id[:8]}.cc.jsonl"
        fid = _store_temp_export(
            _write_cc, filename, "application/jsonl", binary=False,
            user_id=user_id, conv_id=conv_id)
        flowfile.set_content(json.dumps({
            "ok": True, "url": f"/files/{fid}/{filename}", "filename": filename,
        }).encode())
        return [flowfile]

    return _UNHANDLED
