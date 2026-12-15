"""Segmented JSONL storage helpers."""

from __future__ import annotations
import logging

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

DEFAULT_MAX_ROWS = int(os.getenv("PAWFLOW_JSONL_SEGMENT_ROWS", "5000") or "5000")
DEFAULT_MAX_BYTES = int(os.getenv("PAWFLOW_JSONL_SEGMENT_BYTES", str(8 * 1024 * 1024)) or str(8 * 1024 * 1024))
_INDEX_NAME = "index.json"
_APPEND_DIAG_MS = float(os.getenv("PAWFLOW_JSONL_APPEND_DIAG_MS", "20") or "20")
_INDEX_CACHE_MAX = int(os.getenv("PAWFLOW_JSONL_INDEX_CACHE_MAX", "256") or "256")
_APPEND_HANDLE_MAX = int(os.getenv("PAWFLOW_JSONL_APPEND_HANDLE_MAX", "128") or "128")
_APPEND_BUFFER_BYTES = int(os.getenv("PAWFLOW_JSONL_APPEND_BUFFER_BYTES", str(1024 * 1024)) or str(1024 * 1024))
_INDEX_FLUSH_ROWS = int(os.getenv("PAWFLOW_JSONL_INDEX_FLUSH_ROWS", "64") or "64")
_INDEX_FLUSH_SECONDS = float(os.getenv("PAWFLOW_JSONL_INDEX_FLUSH_SECONDS", "60.0") or "60.0")
_PATCH_DIAG_MS = float(os.getenv("PAWFLOW_JSONL_PATCH_DIAG_MS", "500") or "500")
_INDEX_CACHE: Dict[str, Dict[str, Any]] = {}
_INDEX_CACHE_LOCK = threading.RLock()
_APPEND_HANDLES: Dict[str, Dict[str, Any]] = {}
_APPEND_HANDLES_LOCK = threading.RLock()

from core._segmented_jsonl_io import (  # noqa: E402
    _SEGMENT_INDEX_VERSION, _SegmentedJsonlIOMixin)




class SegmentedJsonl(_SegmentedJsonlIOMixin):
    """Read/write one logical JSONL stream stored in bounded segment files."""

    def __init__(self, flat_path: Path, max_rows: int = DEFAULT_MAX_ROWS,
                 max_bytes: int = DEFAULT_MAX_BYTES, codec: Any = None):
        self.flat_path = Path(flat_path)
        self.segment_dir = self.flat_path.with_suffix("")
        self.index_path = self.segment_dir / _INDEX_NAME
        self.max_rows = max(1, int(max_rows or DEFAULT_MAX_ROWS))
        self.max_bytes = max(1, int(max_bytes or DEFAULT_MAX_BYTES))
        # Optional row codec (e.g. core.conversation_cipher.RowCodec): when
        # set, content fields are encrypted on write and decrypted on read so
        # every path through this class is consistent. Metadata stays clear,
        # so msg_id-keyed operations (truncate/patch/delete) still work without
        # the key. None == passthrough (identical to the unencrypted path).
        self.codec = codec

    def is_segmented(self) -> bool:
        return self.index_path.exists() or self.segment_dir.is_dir()

    def exists(self) -> bool:
        return self.is_segmented()

    def iter_paths(self) -> List[Path]:
        self._flush_own_append_handles()
        return self._segment_paths()

    def iter_rows(self) -> Iterator[Dict[str, Any]]:
        from core.secret_sanitization import strip_secret_runtime_values

        codec = self.codec
        paths = self.iter_paths()
        last = len(paths) - 1
        for i, path in enumerate(paths):
            strip = self._rows_may_hold_secrets(path, i == last)
            for row in self._iter_file(path):
                decoded = codec.decode(row) if codec is not None else row
                yield strip_secret_runtime_values(decoded) if strip else decoded

    def _rows_may_hold_secrets(self, path: Path, is_tail: bool) -> bool:
        """Whether rows read from ``path`` need strip_secret_runtime_values.

        A sealed plaintext segment whose bytes never mention a runtime secret
        key has nothing to strip. Walking every row recursively anyway was
        21.6 % of the server's CPU while agents searched the 2.3 M-row Ultima7
        transcript (2026-10-31). The open tail can grow between this check and
        the read, and encrypted rows hide their content, so both are always
        stripped.
        """
        if is_tail or self.codec is not None:
            return True
        from core.secret_sanitization import SECRET_RUNTIME_KEY_NEEDLES

        return self._segment_mentions(path, SECRET_RUNTIME_KEY_NEEDLES)

    def iter_rows_in_range(self, field: str, low: float,
                           high: float) -> Iterator[Dict[str, Any]]:
        """Rows of the segments that can hold ``low <= field <= high``.

        ``field`` is ``"ts"`` or ``"seq"``. A sealed segment whose cached
        bounds lie outside the range is skipped without decoding; the tail
        segment and any segment without bounds are always read. Rows are not
        filtered: the caller still tests each one. Bounds leave out a zero or
        missing field, so ``low`` must be positive.
        """
        from core.secret_sanitization import strip_secret_runtime_values

        if low <= 0:
            raise ValueError("iter_rows_in_range needs a positive low bound")
        codec = self.codec
        paths = self.iter_paths()
        bounds = self.field_bounds_by_path()
        for path in paths:
            if path in bounds:
                span = bounds[path].get(field)
                if not span or span[0] > high or span[1] < low:
                    continue
            for row in self._iter_file(path):
                decoded = codec.decode(row) if codec is not None else row
                yield strip_secret_runtime_values(decoded)

    def iter_rows_reverse(self) -> Iterator[Dict[str, Any]]:
        from core.secret_sanitization import strip_secret_runtime_values

        self._flush_own_append_handles()
        codec = self.codec
        paths = self._segment_paths()
        for path in reversed(paths):
            for row in self._iter_file_reverse(path):
                decoded = codec.decode(row) if codec is not None else row
                yield strip_secret_runtime_values(decoded)

    def append_dicts(self, rows: Iterable[Dict[str, Any]]) -> None:
        from core.secret_sanitization import strip_secret_runtime_values

        lines = []
        role_flags = []
        for row in rows:
            row = strip_secret_runtime_values(row)
            role_flags.append(bool(row.get("role")))
            if self.codec is not None:
                row = self.codec.encode(row)
            lines.append(json.dumps(row, ensure_ascii=False) + "\n")
        if not lines:
            return
        self.append_lines(lines, role_flags=role_flags)

    def append_lines(self, lines: Iterable[str],
                     role_flags: Optional[Iterable[bool]] = None) -> None:
        started = time.monotonic()
        timings: Dict[str, float] = {}

        def mark(name: str, t0: float) -> None:
            timings[name] = timings.get(name, 0.0) + ((time.monotonic() - t0) * 1000.0)

        lines = [line if line.endswith("\n") else line + "\n" for line in lines]
        if not lines:
            return
        if role_flags is None:
            role_flags = [self._line_has_role(line) for line in lines]
        else:
            role_flags = list(role_flags)
            if len(role_flags) != len(lines):
                raise ValueError("role_flags must match lines")
        line_sizes = [len(line.encode("utf-8")) for line in lines]
        total_bytes = sum(line_sizes)
        cache_key = self._cache_key()
        t0 = time.monotonic()
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(cache_key)
            if cached is not None:
                cached["last_used"] = time.monotonic()
            directory_ready = bool(
                cached is not None and cached.get("directory_ready"))
        mark("cache", t0)
        # The hot path must not touch filesystem metadata when the index is
        # already cached. Python running on Windows against a WSL UNC path can
        # spend 100ms+ in a single Path.exists() call even when the later
        # append itself is sub-millisecond.
        index_exists = False
        index_missing = False
        segment_dir_exists = False
        if cached is None:
            index_exists = self.index_path.exists()
            index_missing = not index_exists
            segment_dir_exists = self.segment_dir.is_dir()

        if cached is None:
            t0 = time.monotonic()
            self.segment_dir.mkdir(parents=True, exist_ok=True)
            directory_ready = True
            if index_missing and not segment_dir_exists:
                index = {
                    "version": _SEGMENT_INDEX_VERSION,
                    "max_rows": self.max_rows,
                    "max_bytes": self.max_bytes,
                    "segments": [],
                    "total_rows": 0,
                }
                self._remember_index(index)
            else:
                index = self._load_index()
            mark("load_index", t0)
        else:
            index = cached["index"]
        if not directory_ready:
            self.segment_dir.mkdir(parents=True, exist_ok=True)
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.get(cache_key)
            if state is not None:
                state["directory_ready"] = True
        created_segment = False
        pending_by_path: Dict[Path, List[str]] = {}
        for line, line_bytes, has_role in zip(lines, line_sizes, role_flags):
            t0 = time.monotonic()
            before = len(index.get("segments") or [])
            current = self._current_segment(index, next_bytes=line_bytes)
            mark("current_segment", t0)
            created_segment = created_segment or len(index.get("segments") or []) > before
            path = self.segment_dir / current["file"]
            pending_by_path.setdefault(path, []).append(line)
            current["rows"] = int(current.get("rows") or 0) + 1
            if "role_rows" in current:
                current["role_rows"] = int(
                    current.get("role_rows") or 0) + int(bool(has_role))
            current["bytes"] = int(current.get("bytes") or 0) + line_bytes
            index["total_rows"] = int(index.get("total_rows") or 0) + 1
        append_detail = {
            "handle_cache": 0.0,
            "handle_open": 0.0,
            "handle_lock_wait": 0.0,
            "write_call": 0.0,
            "buffer_flush": 0.0,
        }
        for path, path_lines in pending_by_path.items():
            t0 = time.monotonic()
            self._append_lines_to_path(
                path, path_lines, append_detail, ensure_parent=False)
            mark("write", t0)
        for key, value in append_detail.items():
            timings[key] = timings.get(key, 0.0) + value
        t0 = time.monotonic()
        self._remember_index(index)
        mark("remember_index", t0)
        t0 = time.monotonic()
        self._maybe_write_index_hot(index, force=(index_missing or created_segment))
        mark("index_write", t0)
        if created_segment:
            # A segment just sealed: record its msg_ids now, on a background
            # thread. A sealed segment never changes again, so its sidecar is
            # written once -- and building it later on a request path would cost
            # a full segment scan under the conversation lock (56 s for the whole
            # 2026-10-30 log, about 80 ms per segment).
            self._schedule_msg_id_sidecar(index)
        self._log_append_diag(started, len(lines), total_bytes, timings)

    def _schedule_msg_id_sidecar(self, index: Dict[str, Any]) -> None:
        """Queue sidecar builds for every sealed segment that lacks one."""
        sealed = [s.get("file") for s in (index.get("segments") or [])[:-1]]
        if not sealed:
            return
        paths = [self.segment_dir / name for name in sealed if name]

        def _build() -> None:
            for path in paths:
                try:
                    self.build_msg_id_sidecar(path)
                except Exception:
                    logging.getLogger(__name__).debug(
                        "msg_id sidecar build failed for %s", path.name,
                        exc_info=True)

        try:
            threading.Thread(target=_build, daemon=True,
                             name=f"msg-id-sidecars-{self.segment_dir.name}").start()
        except RuntimeError:
            logging.getLogger(__name__).debug(
                "could not start msg_id sidecar builder", exc_info=True)

    def _log_append_diag(self, started: float, rows: int, total_bytes: int,
                         timings: Dict[str, float]) -> None:
        total_ms = (time.monotonic() - started) * 1000.0
        if total_ms < _APPEND_DIAG_MS:
            return
        logging.getLogger(__name__).warning(
            "[segjsonl] append slow path=%s rows=%d bytes=%d total_ms=%.1f "
            "cache=%.1f load_index=%.1f current_segment=%.1f "
            "write=%.1f handle_cache=%.1f handle_open=%.1f "
            "handle_lock_wait=%.1f write_call=%.1f buffer_flush=%.1f "
            "remember_index=%.1f index_write=%.1f",
            str(self.flat_path), rows, total_bytes, total_ms,
            timings.get("cache", 0.0),
            timings.get("load_index", 0.0),
            timings.get("current_segment", 0.0),
            timings.get("write", 0.0),
            timings.get("handle_cache", 0.0),
            timings.get("handle_open", 0.0),
            timings.get("handle_lock_wait", 0.0),
            timings.get("write_call", 0.0),
            timings.get("buffer_flush", 0.0),
            timings.get("remember_index", 0.0),
            timings.get("index_write", 0.0),
        )

    def replace_dicts(self, rows: Iterable[Dict[str, Any]]) -> None:
        """Replace the whole stream with ``rows``, streamed.

        ``rows`` may be a generator reading this same log: rows are written
        one by one into a staging directory that replaces the live one only
        at the end, so memory stays bounded by one row whatever the size of
        the stream.
        """
        self._commit_staged(self._stage_lines(self._encoded_lines(rows)))

    def _encoded_lines(self, rows: Iterable[Dict[str, Any]]
                       ) -> Iterator[Tuple[str, bool]]:
        """Yield ``(jsonl_line, has_role)`` for each row, sanitized/encoded."""
        from core.secret_sanitization import strip_secret_runtime_values

        for row in rows:
            row = strip_secret_runtime_values(row)
            has_role = bool(row.get("role"))
            if self.codec is not None:
                row = self.codec.encode(row)
            yield json.dumps(row, ensure_ascii=False) + "\n", has_role

    def truncate_after_msg_id(self, msg_id: str) -> Dict[str, Any]:
        """Keep rows through ``msg_id`` and discard everything after it.

        This is the hot path for restart-from. For segmented logs it searches
        segments from the tail, rewrites only the segment that contains the
        boundary row, and unlinks later segments. It avoids materializing the
        whole logical stream just to drop a suffix.
        """
        msg_id = str(msg_id or "").strip()
        if not msg_id or not self.exists():
            return {"found": False, "kept_rows": 0, "boundary": None}

        self._flush_own_append_handles()

        paths = sorted(self.segment_dir.glob("*.jsonl")) if self.segment_dir.is_dir() else []
        if not paths:
            return {"found": False, "kept_rows": 0, "boundary": None}

        index = self._load_index()
        indexed = {
            str(item.get("file") or ""): dict(item)
            for item in index.get("segments") or []
        }

        target_idx = -1
        target_rows: List[Dict[str, Any]] = []
        boundary = None
        boundary_row_idx = -1
        for idx in range(len(paths) - 1, -1, -1):
            rows = list(self._iter_file(paths[idx]))
            for row_idx in range(len(rows) - 1, -1, -1):
                row = rows[row_idx]
                if row.get("msg_id") == msg_id:
                    target_idx = idx
                    target_rows = rows
                    boundary = row
                    boundary_row_idx = row_idx
                    break
            if target_idx >= 0:
                break

        if target_idx < 0:
            return {"found": False, "kept_rows": 0, "boundary": None}

        from core.secret_sanitization import strip_secret_runtime_values

        kept_target_rows = [
            strip_secret_runtime_values(row)
            for row in target_rows[:boundary_row_idx + 1]
        ]
        boundary = strip_secret_runtime_values(boundary)
        target_path = paths[target_idx]
        self._replace_rows_in_path(target_path, kept_target_rows)

        for path in paths[target_idx + 1:]:
            self._close_append_handles(path)
            try:
                path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass

        segments = []
        total_rows = 0
        for path in paths[:target_idx]:
            item = indexed.get(path.name)
            if item is None:
                item = {
                    "file": path.name,
                    "rows": sum(1 for _ in self._iter_file(path)),
                    "bytes": path.stat().st_size if path.exists() else 0,
                }
            else:
                item["file"] = path.name
            total_rows += int(item.get("rows") or 0)
            segments.append(item)

        target_item = {
            "file": target_path.name,
            "rows": len(kept_target_rows),
            "role_rows": sum(1 for row in kept_target_rows if row.get("role")),
            "bytes": target_path.stat().st_size if target_path.exists() else 0,
        }
        total_rows += len(kept_target_rows)
        segments.append(target_item)

        new_index = {
            "version": (_SEGMENT_INDEX_VERSION if all(
                "role_rows" in item for item in segments) else 1),
            "max_rows": self.max_rows,
            "max_bytes": self.max_bytes,
            "segments": segments,
            "total_rows": total_rows,
        }
        self._remember_index(new_index, flushed=True)
        self._write_index(new_index)
        return {"found": True, "kept_rows": total_rows, "boundary": boundary}

    def prewarm_append(self) -> None:
        """Create the first append handle before a latency-sensitive write."""
        cache_key = self._cache_key()
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(cache_key)
            index = cached["index"] if cached is not None else None
        if index is None:
            self.segment_dir.mkdir(parents=True, exist_ok=True)
            index = self._load_index()
        else:
            self.segment_dir.mkdir(parents=True, exist_ok=True)
        current = self._current_segment(index)
        # If prewarm creates an empty segment, persist the matching empty index
        # now. Otherwise the next reader/seed path sees a segment directory
        # with no index and falls back to glob/rebuild work in a user path.
        self._remember_index(index, flushed=True)
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.get(cache_key)
            if state is not None:
                state["directory_ready"] = True
        if not self.index_path.exists():
            self._write_index_hot(index)
        self._append_lines_to_path(
            self.segment_dir / current["file"], [], ensure_parent=False)

    def delete(self) -> None:
        self._close_append_handles(self.segment_dir)
        self._close_append_handles(self.flat_path)
        if self.flat_path.exists():
            self.flat_path.unlink()
        if self.segment_dir.exists():
            shutil.rmtree(self.segment_dir)
        with _INDEX_CACHE_LOCK:
            _INDEX_CACHE.pop(self._cache_key(), None)

    def replace_lines(self, lines: Iterable[str],
                      role_flags: Optional[Iterable[bool]] = None) -> None:
        """Replace the whole stream with ``lines``, streamed (see replace_dicts)."""
        role_iter = iter(role_flags) if role_flags is not None else None

        def _pairs() -> Iterator[Tuple[str, bool]]:
            for line in lines:
                line = line if line.endswith("\n") else line + "\n"
                has_role = (bool(next(role_iter)) if role_iter is not None
                            else self._line_has_role(line))
                yield line, has_role

        self._commit_staged(self._stage_lines(_pairs()))

    def _stage_lines(self, pairs: Iterable[Tuple[str, bool]]
                     ) -> Tuple[Path, Dict[str, Any]]:
        """Write ``(line, has_role)`` pairs into a staging segment directory.

        Each line goes straight to its segment file through one open handle;
        nothing is buffered beyond the current line. Returns the staging
        directory and its index; the caller commits or discards it.
        """
        self._close_append_handles(self.segment_dir)
        self._close_append_handles(self.flat_path)
        self.flat_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = self.segment_dir.with_name(self.segment_dir.name + ".tmp")
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        index = {
            "version": _SEGMENT_INDEX_VERSION,
            "max_rows": self.max_rows,
            "max_bytes": self.max_bytes,
            "segments": [],
            "total_rows": 0,
        }
        handle = None
        handle_name = ""
        try:
            for line, has_role in pairs:
                line_bytes = len(line.encode("utf-8"))
                current = self._current_segment(
                    index, tmp_dir, next_bytes=line_bytes)
                if current["file"] != handle_name:
                    if handle is not None:
                        handle.close()
                    handle_name = current["file"]
                    handle = open(tmp_dir / handle_name, "w", encoding="utf-8")
                handle.write(line)
                current["rows"] = int(current.get("rows") or 0) + 1
                current["role_rows"] = int(
                    current.get("role_rows") or 0) + int(has_role)
                current["bytes"] = int(current.get("bytes") or 0) + line_bytes
                index["total_rows"] = int(index.get("total_rows") or 0) + 1
        except BaseException:
            if handle is not None:
                handle.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        if handle is not None:
            handle.close()
        (tmp_dir / _INDEX_NAME).write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        return tmp_dir, index

    def _commit_staged(self, staged: Tuple[Path, Dict[str, Any]]) -> None:
        """Swap a staging directory from _stage_lines in as the live stream."""
        tmp_dir, index = staged
        if self.segment_dir.exists():
            shutil.rmtree(self.segment_dir)
        tmp_dir.replace(self.segment_dir)
        if self.flat_path.exists():
            self.flat_path.unlink()
        self._remember_index(index, flushed=True)

    def rewrite(self, transform: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> int:
        """Apply ``transform`` to every row, streamed; None drops the row.

        The rewritten stream is staged row by row and swapped in only when a
        row changed; memory stays bounded by one row.
        """
        changed = 0

        def _rows() -> Iterator[Dict[str, Any]]:
            nonlocal changed
            for row in self.iter_rows():
                new_row = transform(dict(row))
                if new_row is None:
                    changed += 1
                    continue
                if new_row != row:
                    changed += 1
                yield new_row

        staged = self._stage_lines(self._encoded_lines(_rows()))
        if changed:
            self._commit_staged(staged)
        else:
            shutil.rmtree(staged[0], ignore_errors=True)
        return changed

    def patch_first_by_msg_id(self, msg_id: str,
                              fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Patch one message row without rewriting every segment."""
        if not msg_id or not fields or not self.exists():
            return None
        from core.secret_sanitization import strip_secret_runtime_values

        started = time.monotonic()
        stages = {"find": 0.0, "flush": 0.0, "scan": 0.0,
                  "locate": 0.0, "write": 0.0}
        scanned = 0
        patched: Optional[Dict[str, Any]] = None
        fields = strip_secret_runtime_values(fields)
        needles = self._msg_id_needles(msg_id)
        # Asking where the id lives beats walking the log: the tail is where a
        # live row is, and the sidecars locate an older one. This step is timed:
        # it once cost 5,843 ms inside a 6,057 ms patch while the log blamed no
        # stage at all, because it ran outside every measurement (2026-10-30).
        t_find = time.monotonic()
        owner = self.find_segment_for_msg_id(msg_id)
        stages["find"] = time.monotonic() - t_find
        paths = [owner] if owner is not None else []
        try:
            for path in reversed(paths):
                t0 = time.monotonic()
                self.flush_append_handles(path)
                t1 = time.monotonic()
                # Most patches look for a row that is not in this log at all
                # (a conversation patches the transcript and EVERY agent's
                # context). Decoding each segment's JSON only to learn that
                # held the conversation lock for 25 s on a large conversation
                # (2026-09-26). msg_id is stored in clear: skip segments whose
                # bytes do not contain it.
                data = self._segment_bytes_mentioning(path, needles)
                t2 = time.monotonic()
                stages["flush"] += t1 - t0
                stages["scan"] += t2 - t1
                scanned += 1
                if data is None:
                    continue
                # Only the matching line is decoded and re-encoded. Round-
                # tripping every row of the segment, in each stream of the
                # conversation, kept the conversation lock for up to 37 s on
                # every turn_final patch (2026-09-29).
                located = self._locate_msg_id_line(data, msg_id, needles)
                stages["locate"] += time.monotonic() - t2
                if located is None:
                    continue
                start, end, row = located
                # Work in decoded (plaintext) space so caller-supplied fields
                # merge correctly and change-detection is logical, then
                # re-encode for storage. msg_id is clear, so the match above
                # needs no key.
                codec = self.codec
                decoded = codec.decode(row) if codec is not None else row
                decoded = strip_secret_runtime_values(decoded)
                updated = dict(decoded)
                updated.update(fields)
                if updated != decoded:
                    t3 = time.monotonic()
                    stored = codec.encode(updated) if codec is not None else updated
                    line = (json.dumps(stored, ensure_ascii=False) + "\n").encode("utf-8")
                    role_delta = int(bool(stored.get("role"))) - int(bool(row.get("role")))
                    self._splice_line_in_path(path, data, start, end, line,
                                              role_delta=role_delta)
                    stages["write"] += time.monotonic() - t3
                patched = updated
                return patched
            return None
        finally:
            total_ms = (time.monotonic() - started) * 1000.0
            if total_ms >= _PATCH_DIAG_MS:
                logging.getLogger(__name__).warning(
                    "[segjsonl] patch slow path=%s msg_id=%s found=%s "
                    "segments=%d scanned=%d total_ms=%.1f %s",
                    self.flat_path, msg_id, patched is not None, len(paths),
                    scanned, total_ms,
                    " ".join(f"{name}_ms={secs * 1000.0:.1f}"
                             for name, secs in stages.items()))

    @staticmethod
    def _msg_id_needles(msg_id: str) -> tuple:
        """The msg_id as it may appear in a JSON line, however it was dumped."""
        text = str(msg_id)
        forms = (text, json.dumps(text)[1:-1],
                 json.dumps(text, ensure_ascii=False)[1:-1])
        return tuple(dict.fromkeys(form.encode("utf-8") for form in forms))

    @staticmethod
    def _segment_mentions(path: Path, needles: tuple) -> bool:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return False
        return any(needle in data for needle in needles)

    @staticmethod
    def _segment_bytes_mentioning(path: Path, needles: tuple) -> Optional[bytes]:
        """The segment's bytes when they contain a needle, else None."""
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return None
        return data if any(needle in data for needle in needles) else None

    @staticmethod
    def _locate_msg_id_line(data: bytes, msg_id: str, needles: tuple):
        """``(start, end, row)`` of the first line whose row has ``msg_id``.

        A needle can also occur in another row (a turn_id, a quoted id in
        content), so each hit's line is decoded and its msg_id checked.
        """
        pos = 0
        while True:
            hits = [i for i in (data.find(n, pos) for n in needles) if i >= 0]
            if not hits:
                return None
            hit = min(hits)
            start = data.rfind(b"\n", 0, hit) + 1
            end = data.find(b"\n", hit)
            end = len(data) if end < 0 else end + 1
            try:
                row = json.loads(data[start:end])
            except ValueError:
                row = None
            if isinstance(row, dict) and row.get("msg_id") == msg_id:
                return start, end, row
            pos = end

    def delete_by_msg_ids(self, msg_ids: set) -> int:
        """Delete rows matching msg_id/trace_id, rewriting touched segments only."""
        targets = {str(mid) for mid in (msg_ids or set()) if str(mid)}
        if not targets or not self.exists():
            return 0
        paths = self._segment_paths()
        deleted = 0
        for path in paths:
            self.flush_append_handles(path)
            rows = list(self._iter_file(path))
            kept = [
                row for row in rows
                if row.get("msg_id") not in targets
                and row.get("trace_id") not in targets
            ]
            if len(kept) == len(rows):
                continue
            deleted += len(rows) - len(kept)
            self._replace_rows_in_path(path, kept)
        return deleted

    def total_rows(self) -> int:
        self._flush_own_append_handles()
        return int(self._rebuild_index_from_segments().get("total_rows") or 0)

    def latest_mtime(self) -> float:
        self._flush_own_append_handles()
        mtimes = [p.stat().st_mtime for p in self.iter_paths() if p.exists()]
        if self.index_path.exists():
            mtimes.append(self.index_path.stat().st_mtime)
        return max(mtimes) if mtimes else 0.0

    def _flush_own_append_handles(self) -> None:
        self.flush_append_handles(self.segment_dir)
        self.flush_append_handles(self.flat_path)

    def _load_index(self) -> Dict[str, Any]:
        cache_key = self._cache_key()
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(cache_key)
            if cached is not None:
                return cached["index"]
        if self.index_path.exists():
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("version", 1)
                    data.setdefault("max_rows", self.max_rows)
                    data.setdefault("max_bytes", self.max_bytes)
                    data.setdefault("segments", [])
                    data.setdefault("total_rows", sum(int(s.get("rows") or 0) for s in data.get("segments") or []))
                    self._remember_index(data, flushed=True)
                    return data
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
        data = {
            "version": _SEGMENT_INDEX_VERSION,
            "max_rows": self.max_rows,
            "max_bytes": self.max_bytes,
            "segments": [],
            "total_rows": 0,
        }
        self._remember_index(data)
        return data

    def _rebuild_index_from_segments(self) -> Dict[str, Any]:
        segments = []
        if self.segment_dir.is_dir():
            for path in sorted(self.segment_dir.glob("*.jsonl")):
                rows = 0
                role_rows = 0
                for row in self._iter_file(path):
                    rows += 1
                    role_rows += int(bool(row.get("role")))
                segments.append({
                    "file": path.name,
                    "rows": rows,
                    "role_rows": role_rows,
                    "bytes": path.stat().st_size,
                })
        data = {
            "version": _SEGMENT_INDEX_VERSION,
            "max_rows": self.max_rows,
            "max_bytes": self.max_bytes,
            "segments": segments,
            "total_rows": sum(s["rows"] for s in segments),
        }
        self._remember_index(data, flushed=True)
        if segments and not self._defer_hot_index_writes():
            self._write_index_hot(data)
        return data

    def _cache_key(self) -> str:
        return str(self.segment_dir)

    @staticmethod
    def _append_lines_to_path(path: Path, lines: List[str],
                              timings: Optional[Dict[str, float]] = None,
                              ensure_parent: bool = True) -> None:
        """Append with a hot file handle.

        On Windows/WSL mounts, repeated tiny writes through the host path can
        stall. Keep one buffered append handle per segment path and flush only
        when the buffer fills, when a reader needs current contents, or before
        the writer publishes SSE events.
        """
        key = str(path)
        started = time.monotonic()
        with _APPEND_HANDLES_LOCK:
            state = _APPEND_HANDLES.get(key)
            if state is None or getattr(state.get("fh"), "closed", True):
                open_started = time.monotonic()
                if ensure_parent:
                    path.parent.mkdir(parents=True, exist_ok=True)
                state = {
                    "fh": open(path, "ab", buffering=max(0, _APPEND_BUFFER_BYTES)),
                    "lock": threading.RLock(),
                    "last_used": time.monotonic(),
                    "buffered_bytes": 0,
                }
                _APPEND_HANDLES[key] = state
                SegmentedJsonl._trim_append_handles_locked()
                if timings is not None:
                    timings["handle_open"] = timings.get("handle_open", 0.0) + (
                        (time.monotonic() - open_started) * 1000.0)
            else:
                state["last_used"] = time.monotonic()
            fh = state["fh"]
            lock = state["lock"]
        if timings is not None:
            timings["handle_cache"] = timings.get("handle_cache", 0.0) + (
                (time.monotonic() - started) * 1000.0)
        lock_started = time.monotonic()
        with lock:
            if timings is not None:
                timings["handle_lock_wait"] = timings.get("handle_lock_wait", 0.0) + (
                    (time.monotonic() - lock_started) * 1000.0)
            write_started = time.monotonic()
            payload = "".join(lines).encode("utf-8")
            fh.write(payload)
            state["buffered_bytes"] = int(state.get("buffered_bytes") or 0) + len(payload)
            if timings is not None:
                timings["write_call"] = timings.get("write_call", 0.0) + (
                    (time.monotonic() - write_started) * 1000.0)
            if int(state.get("buffered_bytes") or 0) >= max(1, _APPEND_BUFFER_BYTES):
                flush_started = time.monotonic()
                fh.flush()
                state["buffered_bytes"] = 0
                if timings is not None:
                    timings["buffer_flush"] = timings.get("buffer_flush", 0.0) + (
                        (time.monotonic() - flush_started) * 1000.0)

    @staticmethod
    def _trim_append_handles_locked() -> None:
        """Close least-recently-used append handles while lock is held."""
        limit = max(1, _APPEND_HANDLE_MAX)
        overflow = len(_APPEND_HANDLES) - limit
        if overflow <= 0:
            return
        victims = sorted(
            _APPEND_HANDLES.items(),
            key=lambda item: float(item[1].get("last_used") or 0.0),
        )[:overflow]
        for key, state in victims:
            lock = state.get("lock")
            if lock is not None and not lock.acquire(blocking=False):
                continue
            _APPEND_HANDLES.pop(key, None)
            try:
                state["fh"].flush()
                state["fh"].close()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
            finally:
                if lock is not None:
                    lock.release()

    @staticmethod
    def _close_append_handles(root: Path) -> None:
        root_s = str(root)
        prefix = root_s + os.sep
        with _APPEND_HANDLES_LOCK:
            keys = [
                key for key in _APPEND_HANDLES
                if key == root_s or key.startswith(prefix)
            ]
            states = [_APPEND_HANDLES.pop(key) for key in keys]
        for state in states:
            try:
                state["fh"].flush()
                state["fh"].close()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

    @staticmethod
    def close_append_handles(root: Path) -> None:
        SegmentedJsonl._close_append_handles(root)

    @staticmethod
    def invalidate_index_cache(root: Path) -> None:
        root_s = str(root)
        prefix = root_s + os.sep
        with _INDEX_CACHE_LOCK:
            keys = [
                key for key in _INDEX_CACHE
                if key == root_s or key.startswith(prefix)
            ]
            for key in keys:
                _INDEX_CACHE.pop(key, None)

    @staticmethod
    def close_all_append_handles() -> None:
        with _APPEND_HANDLES_LOCK:
            states = list(_APPEND_HANDLES.values())
            _APPEND_HANDLES.clear()
        for state in states:
            try:
                state["fh"].flush()
                state["fh"].close()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

    @staticmethod
    def flush_append_handles(root: Path) -> None:
        root_s = str(root)
        prefix = root_s + os.sep
        with _APPEND_HANDLES_LOCK:
            states = [
                state for key, state in _APPEND_HANDLES.items()
                if key == root_s or key.startswith(prefix)
            ]
        for state in states:
            lock = state.get("lock")
            fh = state.get("fh")
            if fh is None or getattr(fh, "closed", True):
                continue
            try:
                with lock:
                    fh.flush()
                    state["buffered_bytes"] = 0
                    state["last_used"] = time.monotonic()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
        SegmentedJsonl.flush_dirty_indexes(root)

    @staticmethod
    def flush_dirty_indexes(root: Path, force: bool = False) -> None:
        root_s = str(root)
        prefix = root_s + os.sep
        now = time.monotonic()
        pending: List[Dict[str, Any]] = []
        with _INDEX_CACHE_LOCK:
            for key, state in _INDEX_CACHE.items():
                if key != root_s and not key.startswith(prefix):
                    continue
                if not state.get("dirty"):
                    continue
                index = state.get("index")
                if not isinstance(index, dict):
                    continue
                total = int(index.get("total_rows") or 0)
                last_flush = float(state.get("last_flush") or 0.0)
                last_rows = int(state.get("last_rows") or 0)
                if (not force
                        and total - last_rows < max(1, _INDEX_FLUSH_ROWS)
                        and now - last_flush < max(0.0, _INDEX_FLUSH_SECONDS)):
                    continue
                state["last_flush"] = now
                state["last_rows"] = total
                state["dirty"] = False
                pending.append({"key": key, "index": index})
        for item in pending:
            SegmentedJsonl(Path(item["key"] + ".jsonl"))._write_index_hot(item["index"])

    @staticmethod
    def flush_all_append_handles() -> None:
        with _APPEND_HANDLES_LOCK:
            states = list(_APPEND_HANDLES.values())
        for state in states:
            lock = state.get("lock")
            fh = state.get("fh")
            if fh is None or getattr(fh, "closed", True):
                continue
            try:
                with lock:
                    fh.flush()
                    state["buffered_bytes"] = 0
                    state["last_used"] = time.monotonic()
            except Exception:
                logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

    def _remember_index(self, index: Dict[str, Any], flushed: bool = False) -> None:
        now = time.monotonic()
        total = int(index.get("total_rows") or 0)
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.setdefault(self._cache_key(), {})
            state["index"] = index
            state["last_used"] = now
            state.setdefault("last_flush", 0.0)
            state.setdefault("last_rows", 0)
            if flushed:
                state["last_flush"] = now
                state["last_rows"] = total
            self._trim_index_cache_locked()

    def _index_verified(self) -> bool:
        """Whether the cached index was checked against its segment sizes.

        The flag lives in the cache entry, not in index.json: a fresh load
        from disk (restart, eviction, invalidation) starts unverified.
        """
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.get(self._cache_key())
            return bool(state and state.get("verified"))

    def _mark_index_verified(self) -> None:
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.get(self._cache_key())
            if state is not None:
                state["verified"] = True

    @staticmethod
    def _trim_index_cache_locked() -> None:
        limit = max(1, _INDEX_CACHE_MAX)
        overflow = len(_INDEX_CACHE) - limit
        if overflow <= 0:
            return
        victims = sorted(
            _INDEX_CACHE.items(),
            key=lambda item: float(item[1].get("last_used") or 0.0),
        )[:overflow]
        for key, _state in victims:
            _INDEX_CACHE.pop(key, None)

    def _maybe_write_index_hot(self, index: Dict[str, Any], force: bool = False) -> None:
        """Persist hot index metadata when it materially helps readers.

        Segment rows are the durable source of truth; index.json is a cache.
        When Python runs on Windows against a WSL UNC path, rewriting this
        cache file can be hundreds of milliseconds slower than appending the
        actual JSONL row.
        Do not let the wall-clock flush interval run inside append_message's
        conversation lock. The timed flush is handled by flush_dirty_indexes(),
        outside the append hot path; appends only write the index when creating
        a new stream/segment or after enough rows have accumulated.
        """
        total = int(index.get("total_rows") or 0)
        now = time.monotonic()
        should_write = force
        defer_write = self._defer_hot_index_writes()
        with _INDEX_CACHE_LOCK:
            state = _INDEX_CACHE.setdefault(self._cache_key(), {"index": index})
            state["index"] = index
            last_rows = int(state.get("last_rows") or 0)
            rows_due = total - last_rows >= max(1, _INDEX_FLUSH_ROWS)
            should_write = should_write or rows_due
            if defer_write:
                state["dirty"] = True
                state["last_used"] = now
                should_write = False
            elif should_write:
                state["last_flush"] = now
                state["last_rows"] = total
                state["dirty"] = False
            else:
                state["dirty"] = True
                state["last_used"] = now
        if not should_write:
            return
        self._write_index_hot(index)
