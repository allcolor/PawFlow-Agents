"""ConversationStore transcript load/page + display traces + context-usage."""

import json
import logging
import re
import shutil
import subprocess  # nosec B404 -- fixed argv, no shell
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.segmented_jsonl import SegmentedJsonl

logger = logging.getLogger(__name__)
# Split out of conversation_store.py for the <=800-line rule; composed back into
# ConversationStore (invariant 2: MRO/shared state on the host).

from core._conversation_store_base import (  # noqa: F401,E402
    _CTX_CACHE_MAX_MESSAGES, _CTX_CACHE_MAX_CHARS, _CTX_CACHE_MAX_CONVS, _CONV_LOCK_DIAG_MS, _GIT_RETENTION_DAYS, _GIT_RETENTION_COMMITS, _GIT_RETENTION_INTERVAL_SEC, _HOT_METADATA_FLUSH_INTERVAL_SEC, _HOT_METADATA_FLUSH_MSG_DELTA, _HOT_METADATA_KEYS, _HOT_METADATA_EXECUTOR, _GIT_RETENTION_EXECUTOR, _GIT_RETENTION_RUNNING, _GIT_RETENTION_RUNNING_LOCK, ConversationLockedError, _ConversationTimedRLock)

# Row fields the full-text index (core/conversation_index.py) reads.
_INDEXED_PATCH_FIELDS = frozenset({"content", "role", "ts", "msg_id"})


class _CsTranscriptMixin:
    """transcript load/page + display traces + context-usage."""

    @staticmethod
    def _is_trace_update_row(row: Dict[str, Any]) -> bool:
        return row.get("t") == "trace_update"

    @staticmethod
    def _apply_trace_update(anchor: Dict[str, Any],
                            update: Dict[str, Any]) -> None:
        entry = update.get("entry") or {}
        content_update = update.get("content_update") or ""
        if entry:
            trace = list(anchor.get("trace") or [])
            trace.append(entry)
            anchor["trace"] = trace
        if content_update:
            anchor["content"] = (anchor.get("content") or "") + content_update

    @classmethod
    def _compose_display_traces(cls, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Merge append-only trace_update rows into their display trace anchor."""
        out: List[Dict[str, Any]] = []
        anchors: Dict[str, Dict[str, Any]] = {}
        pending: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            if cls._is_trace_update_row(row):
                trace_id = row.get("trace_id") or ""
                if not trace_id:
                    continue
                anchor = anchors.get(trace_id)
                if anchor is not None:
                    cls._apply_trace_update(anchor, row)
                else:
                    pending.setdefault(trace_id, []).append(row)
                continue
            if not row.get("role"):
                continue
            msg = dict(row)
            if msg.get("role") == "sub_agent_trace":
                trace_id = msg.get("trace_id") or ""
                if trace_id:
                    anchors[trace_id] = msg
                    for update in pending.pop(trace_id, []):
                        cls._apply_trace_update(msg, update)
            out.append(msg)
        return out

    # There is deliberately NO method returning a whole transcript.
    # A conversation is never materialized in memory, whatever the caller:
    # read a bounded tail (load_page / load_transcript_tail_for_agent /
    # load_shared_tail), the compacted context (load_compacted_shared_for_agent),
    # one message (find_message), or walk it in bounded windows
    # (iter_display_windows). A whole-transcript read OOM-killed the server
    # on a 13 GB conversation (2026-12-15).

    def readable_by(self, cid: str, user_id: str = "") -> bool:
        """Whether ``cid`` exists and ``user_id`` may read it.

        The ownership check the removed whole-transcript loader applied: an
        empty ``user_id`` or an ownerless conversation passes.
        """
        if not self.exists(cid):
            return False
        if user_id:
            owner = self._load_cache(cid).get("user_id") or ""
            return not owner or owner == user_id
        return True

    def find_message(self, cid: str, msg_id: str,
                     user_id: str = "") -> Optional[Dict]:
        """Return the one transcript message with ``msg_id``, or None.

        Bounded: it goes through the msg_id sidecar index instead of
        materialising the transcript. Completing a published-MCP terminal
        turn used load() to find its request row and held send_agent_message
        for 75 s on an 8.5 GB conversation (2026-11-20).
        """
        msg_id = str(msg_id or "").strip()
        if not msg_id or not self.exists(cid):
            return None
        if user_id:
            cache = self._load_cache(cid)
            if cache["user_id"] and cache["user_id"] != user_id:
                return None
        return self._transcript_log(cid).find_by_msg_ids({msg_id}).get(msg_id)

    def load_delegate_state(self, cid: str, caller: str, user_id: str = "",
                            finished_limit: int = 100,
                            response_limit: int = 200_000) -> Dict[str, Any]:
        """Rebuild one caller's delegate state from the append-only transcript.

        A shared request and its reply carry the same task_id, and so does
        every row of the turn the target answers it in: its tool calls and
        intermediate messages make the request ``running``, and the turn's
        ``turn_final`` row completes it. The target answers one turn at a
        time, so its row under another task_id also completes a turn it left
        without that marker. Isolated and flash delegates persist a
        sub_agent_trace anchor followed by trace_update rows. Streaming those
        rows is the durable counterpart to the process-local live registry
        and finished-result ring: context compaction or a runtime restart
        cannot make an acknowledged delegate disappear from delegate_status or
        delegate_result.

        ``contact`` maps each agent, casefolded, to the time of the last
        delegate row it addressed to the caller, a reply under any task_id or
        a new request. A target does not always answer under the request's
        task_id: it answers a batch under its newest request, a message
        injected into a running turn under that turn's task_id, or the caller
        with a new delegate. delegate_status compares a request with no reply
        of its own to the target's queue and to that time.

        Only the caller's delegate rows are read, memoised per segment and
        persisted per sealed segment, so a call re-reads just the segment
        being appended to, even after a restart; it never materializes the
        full conversation (see core/_conversation_store_delegate_rows.py).
        """
        empty = {"live": [], "finished": [], "contact": {}}
        if not caller or not self.exists(cid):
            return empty
        if user_id:
            cache = self._load_cache(cid)
            if cache["user_id"] and cache["user_id"] != user_id:
                return empty
        log = self._transcript_log(cid)
        if not log.exists():
            return empty

        caller_key = str(caller).casefold()
        response_limit = max(0, int(response_limit))
        finished_limit = max(0, int(finished_limit))
        active: Dict[str, Dict[str, Any]] = {}
        traces: Dict[str, Dict[str, Any]] = {}
        finished: Dict[str, Dict[str, Any]] = {}
        contact: Dict[str, float] = {}
        # Per target, casefolded: the shared task its open turn answers.
        answering: Dict[str, str] = {}
        order = 0

        def _time(value: Dict[str, Any]) -> float:
            try:
                return float(value.get("timestamp") or value.get("ts") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        def _text(value: Any) -> str:
            if isinstance(value, str):
                return value
            if isinstance(value, list):
                return "".join(
                    str(block.get("text") or "")
                    for block in value if isinstance(block, dict)
                    and block.get("type") == "text"
                )
            return str(value or "")

        def _finish(task_id: str, target: str, status: str, error: str,
                    response: str, finished_at: float, mode: str) -> None:
            nonlocal order
            started = active.pop(task_id, None) or {}
            trace = traces.pop(task_id, None) or {}
            # A task can finish again, in a second turn under its task_id;
            # its duration still runs from the request.
            previous = finished.get(task_id) or {}
            started_at = float(
                started.get("started_at") or trace.get("started_at")
                or previous.get("_started_at") or 0.0)
            target = str(
                target or started.get("target") or trace.get("target") or "")
            mode = str(mode or started.get("mode") or trace.get("mode")
                       or "isolated")
            duration_ms = (
                max(0.0, finished_at - started_at) * 1000
                if started_at and finished_at else 0.0
            )
            order += 1
            finished[task_id] = {
                "caller": caller,
                "target": target,
                "task_id": task_id,
                "status": str(status or "completed"),
                "error": str(error or "")[:500],
                "duration_ms": duration_ms,
                "finished_at": finished_at,
                "response": str(response or "")[:response_limit],
                "mode": mode,
                "_order": order,
                "_started_at": started_at,
            }

        def _close_turn(task_id: str, target: str) -> None:
            """Complete a shared turn that ended without turn_final."""
            last = active[task_id]
            _finish(task_id, target, "completed", "", "",
                    float(last.get("_last_at") or 0.0), "shared")
            finished[task_id]["_response_ref"] = last.get("_last_ref")

        from core._conversation_store_delegate_rows import DELEGATE_ROWS

        for row in DELEGATE_ROWS.rows(cid, log, caller_key):
            if self._is_trace_update_row(row):
                task_id = str(row.get("trace_id") or "")
                trace = traces.get(task_id)
                if trace is None:
                    continue
                content_update = _text(row.get("content_update"))
                if content_update:
                    trace["response"] = (
                        str(trace.get("response") or "") + content_update
                    )[:response_limit]
                entry = row.get("entry") or {}
                if isinstance(entry, dict) and entry.get("type") == "done":
                    _finish(
                        task_id,
                        str(trace.get("target") or ""),
                        str(entry.get("status") or "completed"),
                        str(entry.get("error") or ""),
                        str(trace.get("response") or ""),
                        _time(entry) or _time(row),
                        str(trace.get("mode") or "isolated"),
                    )
                continue

            source = row.get("source") or {}
            if not isinstance(source, dict):
                continue
            role = str(row.get("role") or "")
            if role == "sub_agent_trace":
                if str(source.get("parent_agent") or "").casefold() != caller_key:
                    continue
                task_id = str(
                    source.get("task_id") or row.get("trace_id") or "")
                if not task_id:
                    continue
                target = str(source.get("name") or "")
                mode = "flash" if "::flash::" in target else "isolated"
                finished.pop(task_id, None)
                trace = {
                    "caller": caller,
                    "target": target,
                    "task_id": task_id,
                    "started_at": _time(row),
                    "pending_messages": 0,
                    "mode": mode,
                    "status": "pending",
                    "response": _text(row.get("content"))[:response_limit],
                }
                traces[task_id] = trace
                active[task_id] = {
                    key: value for key, value in trace.items()
                    if key != "response"
                }
                for entry in row.get("trace") or []:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("type") == "done":
                        _finish(
                            task_id, target,
                            str(entry.get("status") or "completed"),
                            str(entry.get("error") or ""),
                            str(trace.get("response") or ""),
                            _time(entry), mode,
                        )
                continue

            if source.get("type") != "agent_delegate":
                continue
            task_id = str(source.get("task_id") or "")
            if not task_id:
                continue
            is_reply = source.get("kind") == "reply"
            sender = str(source.get("from") or "")
            sender_key = sender.casefold()
            to_caller = str(source.get("to") or "").casefold() == caller_key
            if to_caller and sender_key != caller_key:
                contact[sender_key] = max(
                    contact.get(sender_key, 0.0), _time(row))
            if not is_reply and sender_key == caller_key:
                target = str(
                    source.get("to") or source.get("target_agent") or "")
                finished.pop(task_id, None)
                active[task_id] = {
                    "caller": caller,
                    "target": target,
                    "task_id": task_id,
                    "started_at": _time(row),
                    "pending_messages": 0,
                    "mode": "shared",
                    "status": "pending",
                }
            elif is_reply and to_caller:
                # A reply delivered while the caller was busy is persisted
                # again as the caller's user row: it can close the task, not
                # extend one already closed.
                if row.get("role") == "user":
                    if task_id not in finished:
                        _finish(task_id, sender, "completed", "", "",
                                _time(row), "shared")
                        finished[task_id]["_response_ref"] = row.get("_ref")
                    continue
                earlier = answering.pop(sender_key, "")
                if earlier and earlier != task_id and earlier in active:
                    _close_turn(earlier, sender)
                if row.get("terminal"):
                    _finish(task_id, sender, "completed", "", "",
                            _time(row), "shared")
                    # The reply text is read back only if this result is
                    # returned.
                    finished[task_id]["_response_ref"] = row.get("_ref")
                elif task_id in active:
                    running = active[task_id]
                    running["status"] = "running"
                    running["_last_at"] = _time(row)
                    running["_last_ref"] = row.get("_ref")
                    answering[sender_key] = task_id

        ordered_finished = sorted(
            finished.values(),
            key=lambda item: (item.get("finished_at") or 0.0,
                              item.get("_order") or 0),
        )
        if finished_limit:
            ordered_finished = ordered_finished[-finished_limit:]
        else:
            ordered_finished = []
        for item in ordered_finished:
            item.pop("_order", None)
            item.pop("_started_at", None)
            ref = item.pop("_response_ref", None)
            if ref:
                item["response"] = _text(
                    DELEGATE_ROWS.content(log, ref))[:response_limit]
        return {
            "live": [
                {key: value for key, value in item.items()
                 if not key.startswith("_")}
                for item in sorted(
                    active.values(),
                    key=lambda item: item.get("started_at") or 0.0,
                )
            ],
            "finished": ordered_finished,
            "contact": contact,
        }

    def load_range_by_msg_id(self, cid: str,
                             from_msg_id: str,
                             to_msg_id: str,
                             user_id: str = "",
                             max_messages: int = 0) -> Optional[List[Dict]]:
        """Load messages in [from_msg_id, to_msg_id] inclusive.

        Used by read_history(action="range") — drives the bucket nav hints
        that let an agent zoom from a bucket summary back to the exact
        original messages. Returns [] if either id is missing or out of
        order. Returns None when the conversation doesn't exist / the
        user doesn't own it.

        Bounded. Rows are collected only between the two anchors, the scan
        stops at the closing one, and ``max_messages`` caps what is ever held
        at once. This used to materialise the entire transcript just to slice
        it: on a 257k-message conversation that is hundreds of megabytes and
        a full sort per call, and read_history is called in chains -- a
        handful of them was enough to bring the server to its knees.
        """
        if not self.exists(cid):
            return None
        if user_id:
            cache = self._load_cache(cid)
            if cache["user_id"] and cache["user_id"] != user_id:
                return None
        if not from_msg_id or not to_msg_id:
            return []
        log = self._transcript_log(cid)
        if not log.exists():
            return []
        raw: List[Dict[str, Any]] = []
        inside = False
        closed = False
        for row in log.iter_rows():
            if self._is_trace_update_row(row):
                if inside:
                    raw.append(row)
                continue
            if not row.get("role"):
                continue
            # Break on the display row *after* the closing anchor, so the
            # trace_update rows that trail it are still absorbed.
            if closed:
                break
            if not inside:
                if row.get("msg_id") != from_msg_id:
                    continue
                inside = True
            if max_messages <= 0 or len(raw) < max_messages:
                raw.append(row)
            if row.get("msg_id") == to_msg_id:
                closed = True
        # An unterminated range is not a partial answer: to_msg_id missing or
        # sitting before from_msg_id both mean the caller's anchors are wrong.
        if not inside or not closed:
            return []
        return self._compose_display_traces(raw)

    #: Display rows composed at once by the bounded readers below. Large
    #: enough that a trace_update rarely falls outside its anchor's window,
    #: small enough that reading the largest transcript on the instance costs
    #: this many rows of memory instead of all of them.
    _WINDOW_CHUNK = 2000

    def iter_display_windows(self, cid: str, chunk: int = 0):
        """Yield ``(start_index, messages)`` across the whole transcript.

        The bounded counterpart of :meth:`load`, for the callers that really
        must look at every message -- a search, a date range, a filtered
        count. They keep only what they return, so walking the largest
        conversation costs one window, not the conversation.

        ``start_index`` is the absolute display index of the window's first
        message, which is what the callers render as ``[#n]``.
        """
        chunk = int(chunk or self._WINDOW_CHUNK)
        if chunk <= 0 or not self.exists(cid):
            return
        # First content read of the process: physically drop legacy runtime
        # secrets (bounded, per segment, cached; once per conversation).
        self._scrub_persisted_secret_runtime_values(cid)
        log = self._transcript_log(cid)
        if not log.exists():
            return
        raw: List[Dict[str, Any]] = []
        seen = 0
        start_index = 0
        for row in log.iter_rows():
            if self._is_trace_update_row(row):
                raw.append(row)
                continue
            if not row.get("role"):
                continue
            raw.append(row)
            seen += 1
            if seen >= chunk:
                msgs = self._compose_display_traces(raw)
                yield start_index, msgs
                start_index += len(msgs)
                raw = []
                seen = 0
        if seen:
            yield start_index, self._compose_display_traces(raw)

    def iter_display_search_windows(
            self, cid: str, terms: List[str], minimum_matches: int = 1,
            standalone_terms: Optional[List[str]] = None,
            excluded_tool_names: Optional[List[str]] = None):
        """Return plaintext windows whose segment can satisfy a search tier.

        ``None`` requests the exact fallback for encrypted rows. Candidate rows
        still pass through decoding, sanitizing and composing. For lexical
        fallback, ``minimum_matches`` and ``standalone_terms`` reject broad
        one-word segments before their JSON rows are decoded.
        """
        if not self.exists(cid):
            return iter(())
        log = self._transcript_log(cid)
        if log.codec is not None:
            return None
        paths = log.iter_paths()
        if not paths:
            return iter(())
        patterns = []
        for term in terms:
            term = str(term or "")
            if not term:
                continue
            # Match the representation written by json.dumps, including quotes,
            # newlines and backslashes, without putting user text in argv.
            pattern = json.dumps(term, ensure_ascii=False)[1:-1]
            if pattern not in patterns:
                patterns.append(pattern)
        if not patterns:
            return iter(())
        minimum_matches = max(1, int(minimum_matches or 1))
        lowered = [pattern.lower() for pattern in patterns]
        standalone = {
            json.dumps(str(term), ensure_ascii=False)[1:-1].lower()
            for term in (standalone_terms or []) if str(term or "")
        }
        excluded_tools = {
            str(name).casefold() for name in (excluded_tool_names or [])
            if str(name or "")
        }
        excluded_markers = {
            json.dumps(f'<tool_output tool="{name}">')[1:-1].casefold()
            for name in excluded_tools
        }
        excluded_name_markers = {
            f'"tool_name": "{name}"'.casefold() for name in excluded_tools
        }
        ascii_patterns = all(pattern.isascii() for pattern in lowered)
        ascii_patterns = ascii_patterns and all(
            pattern.isascii() for pattern in standalone)
        needles = ([pattern.encode("ascii") for pattern in lowered]
                   if ascii_patterns else lowered)
        standalone_needles = ({pattern.encode("ascii") for pattern in standalone}
                              if ascii_patterns else standalone)

        def _qualifies(haystack) -> bool:
            matches = sum(needle in haystack for needle in needles)
            return (matches >= minimum_matches
                    or any(needle in haystack for needle in standalone_needles))

        def _read_haystack(path):
            if ascii_patterns:
                lines = path.read_bytes().lower().splitlines()
                role_markers = (b'"role": "tool"', b'"role":"tool"')
                markers = tuple(marker.encode("ascii")
                                for marker in excluded_markers)
                name_markers = tuple(marker.encode("ascii")
                                     for marker in excluded_name_markers)
            else:
                lines = path.read_text(
                    encoding="utf-8", errors="replace").lower().splitlines()
                role_markers = ('"role": "tool"', '"role":"tool"')
                markers = tuple(excluded_markers)
                name_markers = tuple(excluded_name_markers)
            if excluded_tools:
                lines = [
                    line for line in lines
                    if not (any(role in line for role in role_markers)
                            and (any(marker in line for marker in markers)
                                 or any(marker in line
                                        for marker in name_markers)))
                ]
            separator = b"\n" if ascii_patterns else "\n"
            return separator.join(lines)

        def _rg_qualified(files):
            """Apply ``_qualifies`` to ``files`` with one rg -P pass per term.

            The Python path reads, lowers and splits every candidate segment
            under the GIL (35 s for one search on a 5 GB transcript); rg
            evaluates the same line exclusion and term threshold outside it.
            ``None`` asks for the Python path.
            """
            exclusion = ""
            if excluded_tools:
                exclusion = '(?!(?=.*"role": ?"tool")(?=.*(?:%s)))' % "|".join(
                    re.escape(marker) for marker in
                    sorted(excluded_markers | excluded_name_markers))
            counts: Dict[str, int] = {}
            standalone_hits = set()
            for pattern in dict.fromkeys(lowered + sorted(standalone)):
                result = subprocess.run(  # nosec B603 -- fixed executable + argv
                    [searcher, "--files-with-matches", "--ignore-case",
                     "--pcre2", "--no-messages", "--regexp",
                     "^" + exclusion + ".*" + re.escape(pattern)]
                    + sorted(files),
                    capture_output=True, text=True, timeout=60, check=False)
                if result.returncode not in (0, 1):
                    logger.debug("history search rg threshold failed: %s",
                                 result.stderr.strip())
                    return None
                for line in result.stdout.splitlines():
                    name = line.strip()
                    if not name:
                        continue
                    counts[name] = counts.get(name, 0) + lowered.count(pattern)
                    if pattern in standalone:
                        standalone_hits.add(name)
            return {name for name, count in counts.items()
                    if count >= minimum_matches} | standalone_hits

        matched = None
        ripgrep = False
        searcher = shutil.which("rg")
        if searcher:
            ripgrep = True
            argv = [searcher, "--files-with-matches", "--fixed-strings",
                    "--ignore-case", "--no-messages", "--file", "-"]
        else:
            searcher = shutil.which("grep") if ascii_patterns else None
            argv = ([searcher, "-F", "-i", "-l", "-f", "-"]
                    if searcher else [])
        if searcher:
            try:
                result = subprocess.run(  # nosec B603 -- fixed executable + argv
                    argv + [str(path) for path in paths],
                    input="\n".join(patterns) + "\n",
                    capture_output=True, text=True, timeout=10, check=False)
                if result.returncode in (0, 1):
                    matched = {line.strip() for line in result.stdout.splitlines()
                               if line.strip()}
                else:
                    logger.debug("history search prefilter failed: %s",
                                 result.stderr.strip())
            except (OSError, subprocess.SubprocessError):
                logger.debug("history search prefilter unavailable",
                             exc_info=True)
        if matched is None:
            matched = set()
            try:
                for path in paths:
                    if _qualifies(_read_haystack(path)):
                        matched.add(str(path))
            except OSError:
                logger.debug("history search Python prefilter failed",
                             exc_info=True)
                return None
        elif minimum_matches > 1 or excluded_tools:
            qualified = None
            if ripgrep and matched:
                try:
                    qualified = _rg_qualified(matched)
                except (OSError, subprocess.SubprocessError):
                    logger.debug("history search rg threshold unavailable",
                                 exc_info=True)
            try:
                matched = qualified if qualified is not None else {
                    str(path) for path in paths
                    if str(path) in matched and _qualifies(_read_haystack(path))
                }
            except OSError:
                logger.debug("history search threshold prefilter failed",
                             exc_info=True)
                return None
        if not matched:
            return iter(())
        selected = {i for i, path in enumerate(paths) if str(path) in matched}
        selected |= {i - 1 for i in selected if i}
        return self._iter_selected_display_windows(cid, log, paths, selected)

    def iter_display_range_windows(self, cid: str, field: str,
                                   low: float, high: float):
        """Windows of the segments that can hold ``low <= field <= high``.

        ``field`` is ``"ts"`` or ``"seq"``. Sealed segments whose bounds lie
        outside the range are skipped without decoding; neighbours of a kept
        segment are kept too, so a trace composed across a boundary stays
        whole. ``None`` requests the full pass (encrypted rows hide their
        bounds).
        """
        if not self.exists(cid):
            return iter(())
        log = self._transcript_log(cid)
        if log.codec is not None:
            return None
        paths = log.iter_paths()
        if not paths:
            return iter(())
        bounds = log.field_bounds_by_path()
        selected = set()
        for i, path in enumerate(paths):
            if path not in bounds:
                selected.add(i)
                continue
            span = bounds[path].get(field)
            if span and span[0] <= high and span[1] >= low:
                selected.add(i)
        if not selected:
            return iter(())
        selected |= {i - 1 for i in selected if i}
        selected |= {i + 1 for i in selected if i + 1 < len(paths)}
        return self._iter_selected_display_windows(cid, log, paths, selected)

    def iter_display_index_windows(self, cid: str, low: int, high: int):
        """Windows of the segments holding display indexes ``low..high``.

        The per-segment display-row counts place the range without decoding
        the prefix: ``range_by_index`` read the transcript from row 0 to its
        end on every call, which on the 2.3 M-row Ultima7 conversation kept
        the GIL busy for every other thread (2026-10-31). Neighbours of a kept
        segment are kept too, so a trace composed across a boundary stays
        whole. ``None`` requests the full pass (encrypted rows are not read
        by the selected-window reader).
        """
        if not self.exists(cid):
            return iter(())
        log = self._transcript_log(cid)
        if log.codec is not None:
            return None
        with self._get_conv_lock(cid):
            paths = log.iter_paths()
            role_rows = log.role_rows_by_path()
        if not paths:
            return iter(())
        selected = set()
        start = 0
        for i, path in enumerate(paths):
            rows = int(role_rows.get(path, 0))
            if start <= high and start + rows > low:
                selected.add(i)
            start += rows
        if not selected:
            return iter(())
        selected |= {i - 1 for i in selected if i}
        selected |= {i + 1 for i in selected if i + 1 < len(paths)}
        return self._iter_selected_display_windows(cid, log, paths, selected)

    def msg_id_at_display_index(self, cid: str, index: int) -> str:
        """Return the msg_id of the message at display ``index``, or "".

        Reads only the segments that hold that index (one bounded window at
        a time), so truncating "after the Nth message" never materializes
        the transcript. Pair it with truncate_after_msg_id.
        """
        try:
            index = int(index)
        except (TypeError, ValueError):
            return ""
        if index < 0:
            return ""
        windows = self.iter_display_index_windows(cid, index, index)
        if windows is None:
            windows = self.iter_display_windows(cid)
        for start, messages in windows:
            if start <= index < start + len(messages):
                return str(messages[index - start].get("msg_id") or "")
            if start > index:
                break
        return ""

    def _iter_selected_display_windows(self, cid: str, log, paths,
                                       selected) -> Any:
        """Display windows of the ``selected`` segment indexes.

        A skipped segment advances the absolute index by its display-row
        count, so ``[#n]`` matches what the full pass would render.
        """
        # A version-1 index is upgraded here. Share the append lock while its
        # active-segment count is measured and persisted so no row can land
        # between those operations.
        with self._get_conv_lock(cid):
            role_rows = log.role_rows_by_path()

        def _windows():
            from core.secret_sanitization import strip_secret_runtime_values

            start_index = 0
            last_match = max(selected)
            tail = len(paths) - 1
            raw: List[Dict[str, Any]] = []
            seen = 0
            for i, path in enumerate(paths):
                if i > last_match:
                    break
                if i not in selected:
                    if seen:
                        messages = self._compose_display_traces(raw)
                        yield start_index, messages
                        start_index += len(messages)
                        raw = []
                        seen = 0
                    start_index += int(role_rows.get(path, 0))
                    continue
                strip = log._rows_may_hold_secrets(path, i == tail)
                for row in log._iter_file(path):
                    if strip:
                        row = strip_secret_runtime_values(row)
                    if self._is_trace_update_row(row):
                        raw.append(row)
                        continue
                    if not row.get("role"):
                        continue
                    raw.append(row)
                    seen += 1
                    if seen >= self._WINDOW_CHUNK:
                        messages = self._compose_display_traces(raw)
                        yield start_index, messages
                        start_index += len(messages)
                        raw = []
                        seen = 0
            if seen:
                yield start_index, self._compose_display_traces(raw)

        return _windows()

    def display_row_count(self, cid: str) -> int:
        """Display rows in the transcript, numbered as read_history numbers.

        ``message_count`` is cached metadata and may count differently; the
        search index needs the count that matches the display windows and
        ``load_window_by_index``. Read from the segment index, no decoding.
        """
        if not self.exists(cid):
            return 0
        log = self._transcript_log(cid)
        if not log.exists():
            return 0
        with self._get_conv_lock(cid):
            return sum(int(n) for n in log.role_rows_by_path().values())

    def history_search_snapshot(self, cid: str) -> Optional[Dict[str, Any]]:
        """What a child process needs to search ``cid``'s transcript.

        Buffered appends are flushed and the segment display counts measured
        under the conversation lock, as the in-process search does. ``bytes``
        is the size of the segments. ``None`` keeps the search in this
        process: there is no transcript, or its rows are encrypted with a key
        only this process holds.
        """
        if not self.exists(cid):
            return None
        log = self._transcript_log(cid)
        if log.codec is not None or not log.exists():
            return None
        with self._get_conv_lock(cid):
            paths = log.iter_paths()
            role_rows = log.role_rows_by_path()
        size = 0
        for path in paths:
            try:
                size += path.stat().st_size
            except OSError:
                continue
        return {
            "transcript_path": str(log.flat_path),
            "paths": [str(path) for path in paths],
            "role_rows": {str(path): int(rows)
                          for path, rows in role_rows.items()},
            "bytes": size,
        }

    def load_window_by_index(self, cid: str, start: int, count: int) -> List[Dict]:
        """``count`` display messages from absolute display index ``start``.

        Segment display-row counts locate the first relevant file without
        decoding the transcript prefix. Reading then stops as soon as the
        window is closed, so an index near the tail costs one segment plus the
        requested page instead of the whole conversation.
        """
        if count <= 0 or start < 0 or not self.exists(cid):
            return []
        log = self._transcript_log(cid)
        if not log.exists():
            return []
        # role_rows is maintained on append by the version-2 segment index.
        # Older indexes are upgraded once by role_rows_by_path(); the upgrade
        # counts display rows without decoding ordinary message payloads.
        with self._get_conv_lock(cid):
            paths = log.iter_paths()
            role_rows = log.role_rows_by_path()
        remaining = start
        first_path = -1
        for path_index, path in enumerate(paths):
            path_rows = int(role_rows.get(path, 0))
            if remaining < path_rows:
                first_path = path_index
                break
            remaining -= path_rows
        if first_path < 0:
            return []

        from core.secret_sanitization import strip_secret_runtime_values

        raw: List[Dict[str, Any]] = []
        idx = 0
        taken = 0
        codec = log.codec
        tail = len(paths) - 1
        for path_index in range(first_path, len(paths)):
            path = paths[path_index]
            strip = log._rows_may_hold_secrets(path, path_index == tail)
            for stored_row in log._iter_file(path):
                row = codec.decode(stored_row) if codec is not None else stored_row
                if strip:
                    row = strip_secret_runtime_values(row)
                if self._is_trace_update_row(row):
                    if taken:
                        raw.append(row)
                    continue
                if not row.get("role"):
                    continue
                if taken >= count:
                    return self._compose_display_traces(raw)
                if idx >= remaining:
                    raw.append(row)
                    taken += 1
                idx += 1
        return self._compose_display_traces(raw)

    def find_display_index(self, cid: str, msg_id: str = "", seq: int = 0,
                           ts: float = 0.0, backward: bool = False) -> int:
        """Absolute display index of an anchor, or -1 when there is none.

        Exactly one anchor is used, in the order msg_id, seq, ts. An exact
        ``seq`` wins; failing that ``backward`` picks the last row at or
        before it and forward picks the first at or after. Costs one streaming
        pass and O(1) memory: the row is tested and dropped.
        """
        if not self.exists(cid):
            return -1
        log = self._transcript_log(cid)
        if not log.exists():
            return -1
        if msg_id:
            return self._find_display_index_by_msg_id(log, cid, msg_id)
        located = self._find_display_index_by_bounds(log, cid, seq, ts,
                                                     backward)
        if located is not None:
            return located
        idx = -1
        best = -1
        for row in log.iter_rows():
            if self._is_trace_update_row(row) or not row.get("role"):
                continue
            idx += 1
            if msg_id:
                if row.get("msg_id") == msg_id:
                    return idx
                continue
            if seq:
                row_seq = int(row.get("seq") or 0)
                if row_seq == seq:
                    return idx
                if not row_seq:
                    continue
                if backward:
                    if row_seq <= seq:
                        best = idx
                elif row_seq >= seq:
                    return idx
                continue
            if ts and float(row.get("ts") or row.get("timestamp") or 0.0) >= ts:
                return idx
        return best

    def _find_display_index_by_bounds(self, log: SegmentedJsonl, cid: str,
                                      seq: int, ts: float,
                                      backward: bool) -> Optional[int]:
        """The answer of the full pass below, reading only segments that can
        hold it. ``None`` asks for the full pass.

        The cached ts/seq bounds of the sealed segments rule out the rest, and
        the display-row counts give each segment's first index, so the prefix
        is never decoded. ``around`` by seq or date read the 2.3 M-row Ultima7
        transcript from row 0 on every call (2026-10-31). A segment without
        bounds (the open tail) is always read.
        """
        if log.codec is not None:
            return None
        field, target = ("seq", float(seq)) if seq else ("ts", float(ts or 0.0))
        if not target:
            return None
        with self._get_conv_lock(cid):
            paths = log.iter_paths()
            role_rows = log.role_rows_by_path()
        bounds = log.field_bounds_by_path()
        starts = []
        start = 0
        for path in paths:
            starts.append(start)
            start += int(role_rows.get(path, 0))

        def _span(path):
            if path not in bounds:
                return None           # unknown: may hold anything
            return bounds[path].get(field) or []

        def _value(row) -> float:
            if field == "seq":
                return float(int(row.get("seq") or 0))
            return float(row.get("ts") or row.get("timestamp") or 0.0)

        def _rows(i):
            idx = starts[i] - 1
            for row in log._iter_file(paths[i]):
                if self._is_trace_update_row(row) or not row.get("role"):
                    continue
                idx += 1
                yield idx, _value(row)

        if not (field == "seq" and backward):
            # First row at or after the target, in display order.
            for i, path in enumerate(paths):
                span = _span(path)
                if span is not None and (not span or span[1] < target):
                    continue
                for idx, value in _rows(i):
                    if value and value >= target:
                        return idx
            return -1
        # Backward seq: the first exact match wins, else the last row before.
        for i, path in enumerate(paths):
            span = _span(path)
            if span is not None and (not span or not span[0] <= target <= span[1]):
                continue
            for idx, value in _rows(i):
                if value == target:
                    return idx
        for i in range(len(paths) - 1, -1, -1):
            span = _span(paths[i])
            if span is not None and (not span or span[0] > target):
                continue
            best = -1
            for idx, value in _rows(i):
                if value and value <= target:
                    best = idx
            if best >= 0:
                return best
        return -1

    def _find_display_index_by_msg_id(self, log: SegmentedJsonl, cid: str,
                                      msg_id: str) -> int:
        """Display index of ``msg_id``: one segment parsed, not the prefix.

        msg_id is stored in clear, so the segment holding it is found from
        the bytes; the rows before it are counted from the segment index.
        """
        with self._get_conv_lock(cid):
            paths = log.iter_paths()
            role_rows = log.role_rows_by_path()
        needles = log._msg_id_needles(msg_id)
        for path_index, path in enumerate(paths):
            if not log._segment_mentions(path, needles):
                continue
            idx = sum(int(role_rows.get(p, 0)) for p in paths[:path_index]) - 1
            for row in log._iter_file(path):
                if self._is_trace_update_row(row) or not row.get("role"):
                    continue
                idx += 1
                if row.get("msg_id") == msg_id:
                    return idx
        return -1

    def load_page(self, cid: str, limit: int = 50, offset: int = 0,
                  user_id: str = "", before_msg_id: str = "") -> Optional[Dict]:
        """Load a paginated slice of the transcript.

        Reads from the END of the JSONL file — only parses the lines needed.
        For a 2000-message conversation with limit=50, offset=0, this reads
        ~50 lines from the tail instead of scanning all 2000.
        When before_msg_id resolves, its exact position takes precedence over
        offset so callers can continue from a rendered message without drift.
        """
        if not self.exists(cid):
            return None
        if user_id:
            cache = self._load_cache(cid)
            if cache["user_id"] and cache["user_id"] != user_id:
                return None
        self._scrub_persisted_secret_runtime_values(cid)
        log = self._transcript_log(cid)
        total = self.message_count(cid)
        # _read_tail reads the file without holding the conv lock.
        # This avoids blocking _commit (set_status, append) while reading
        # large files. The file is append-only so reading stale data is safe
        # (we might miss the very last line, but that's acceptable for pagination).
        if not log.exists():
            if total > 0:
                cached = self._reload_cache(cid)
                self._persist_recomputed_hot_metadata(cid, cached)
            return {"messages": [], "total_count": 0, "offset": 0,
                    "limit": limit, "has_more": False}
        try:
            if before_msg_id:
                # One reverse pass resolves the cursor AND collects its page.
                # Resolving first with _offset_after_msg_id and then reading
                # the tail again decoded every row newer than the cursor
                # twice; at 10,000 messages of depth that doubled the work.
                result = self._read_tail_before_msg_id(
                    log, total, limit, before_msg_id)
                if result is not None:
                    return result
                # Unknown cursor: fall back to the numeric offset, as before.
            result = self._read_tail(log, total, limit, offset)
            if offset == 0 and total > 0 and not result.get("messages"):
                cached = self._reload_cache(cid)
                corrected_total = int(cached.get("msg_count") or 0)
                if corrected_total != total:
                    self._persist_recomputed_hot_metadata(cid, cached)
                    result = self._read_tail(log, corrected_total, limit, offset)
            return result
        except Exception as e:
            logger.error("[convstore] load_page failed %s: %s", cid, e)
            return {"messages": [], "total_count": total, "offset": offset,
                    "limit": limit, "has_more": False}

    def _read_tail_before_msg_id(self, log: SegmentedJsonl, total_msgs: int,
                                 limit: int, msg_id: str) -> Optional[Dict]:
        """Read the ``limit`` display rows immediately before ``msg_id``.

        Single reverse pass: rows at or after the cursor are only counted
        (that count is the resolved offset), rows before it are collected
        exactly as ``_read_tail`` collects a tail. Returns ``None`` when the
        cursor is not in the transcript so the caller can fall back to the
        numeric offset.

        Trace alignment: ``trace_update`` rows are append-only and therefore
        newer than their anchor. Updates met before the cursor is found may
        belong to an anchor inside the page, so they are kept until their
        anchor is seen. An anchor met before the cursor is itself outside
        the page, so its pending updates are dropped and can never keep the
        scan open.
        """
        need = limit + 20  # extra margin for detail-row alignment
        skipped = 0
        found = False
        newer_updates: Dict[str, List[Dict[str, Any]]] = {}
        raw_lines: List[Dict[str, Any]] = []
        display_seen = 0
        pending_trace_ids = set()
        for line in log.iter_rows_reverse():
            is_update = self._is_trace_update_row(line)
            if not found:
                if is_update:
                    trace_id = line.get("trace_id") or ""
                    if trace_id:
                        newer_updates.setdefault(trace_id, []).append(line)
                    continue
                if not line.get("role"):
                    continue
                skipped += 1
                if line.get("role") == "sub_agent_trace":
                    newer_updates.pop(line.get("trace_id") or "", None)
                if line.get("msg_id") == msg_id:
                    found = True
                    for trace_id, updates in newer_updates.items():
                        raw_lines.extend(updates)
                        pending_trace_ids.add(trace_id)
                    newer_updates = {}
                continue
            if is_update:
                raw_lines.append(line)
                trace_id = line.get("trace_id") or ""
                if trace_id:
                    pending_trace_ids.add(trace_id)
                continue
            if line.get("role"):
                raw_lines.append(line)
                display_seen += 1
                if line.get("role") == "sub_agent_trace":
                    pending_trace_ids.discard(line.get("trace_id") or "")
                if display_seen >= need and not pending_trace_ids:
                    break
        if not found:
            return None
        raw_lines.reverse()

        msgs = self._compose_display_traces([dict(line) for line in raw_lines])

        # msgs is chronological and ends right before the cursor row.
        end = len(msgs)
        start = max(0, end - limit)
        # Don't split technical child rows from their assistant anchor.
        while start > 0 and msgs[start].get("role") in ("thinking", "tool_call", "tool"):
            start -= 1
        page = msgs[start:end] if end > 0 else []
        has_more = (total_msgs - skipped - len(page)) > 0

        return {"messages": page, "total_count": total_msgs,
                "offset": skipped, "limit": limit, "has_more": has_more}

    def _read_tail(self, log: SegmentedJsonl, total_msgs: int, limit: int, offset: int) -> Dict:
        """Read the last (offset + limit) display rows from a logical JSONL."""
        need = offset + limit + 20  # extra margin for detail-row alignment
        raw_lines = []
        display_seen = 0
        pending_trace_ids = set()
        for line in log.iter_rows_reverse():
            if self._is_trace_update_row(line):
                raw_lines.append(line)
                trace_id = line.get("trace_id") or ""
                if trace_id:
                    pending_trace_ids.add(trace_id)
                continue
            if line.get("role"):
                raw_lines.append(line)
                display_seen += 1
                if line.get("role") == "sub_agent_trace":
                    pending_trace_ids.discard(line.get("trace_id") or "")
                if display_seen >= need and not pending_trace_ids:
                    break
        raw_lines.reverse()

        msgs = self._compose_display_traces([dict(line) for line in raw_lines])

        # Slice: msgs is chronological, we want the last `limit` before `offset`
        total_tail = len(msgs)
        end = total_tail - offset
        start = max(0, end - limit)
        # Don't split technical child rows from their assistant anchor.
        while start > 0 and msgs[start].get("role") in ("thinking", "tool_call", "tool"):
            start -= 1
        page = msgs[start:end] if end > 0 else []
        has_more = (total_msgs - offset - len(page)) > 0

        return {"messages": page, "total_count": total_msgs,
                "offset": offset, "limit": limit, "has_more": has_more}

    def _patch_stream_paths(self, cid: str) -> List[Path]:
        """Every stream ``patch_message`` searches, in the order it patches them.

        The poller's msg_id sidecar warmer covers the same list, so a patch
        never falls back to reading a stream's segments for want of a sidecar.
        """
        paths = [self._transcript_path(cid), self._shared_ctx_path(cid)]
        conv_dir = self._conv_dir(cid)
        if conv_dir.is_dir():
            for entry in conv_dir.iterdir():
                if entry.is_dir() and self._jsonl_exists(entry / "context.jsonl"):
                    paths.append(entry / "context.jsonl")
        return paths

    def patch_message(self, cid: str, msg_id: str, **fields) -> None:
        """Update an existing message row in transcript and contexts."""
        if not msg_id or not fields:
            return
        patched_line: Dict[str, Any] = {}

        def _patch_stream(path: Path) -> int:
            nonlocal patched_line
            log = self._content_seg(cid, path)
            if not log.exists():
                return 0
            patched = log.patch_first_by_msg_id(msg_id, fields)
            if not patched:
                return 0
            if not patched_line:
                patched_line = patched
            return 1

        lock = self._get_conv_lock(cid)
        patched_streams = 0
        transcript_patched = 0
        with lock:
            streams = self._patch_stream_paths(cid)
            transcript_patched = _patch_stream(streams[0])
            patched_streams += transcript_patched
            for path in streams[1:]:
                patched_streams += _patch_stream(path)
            # The generation tells the search index its rows are stale; it
            # indexes content/role/ts/msg_id. A metadata patch (turn_final,
            # is_error, attachments, source enrichment) leaves those rows
            # valid: bumping for it made every search re-read and re-index
            # the whole transcript (~60 s at 670k rows, 2026-09-29).
            if transcript_patched and _INDEXED_PATCH_FIELDS.intersection(fields):
                self.bump_transcript_generation(cid)
        if not patched_streams:
            # Callers patch durable markers (turn_final, gauges) that later
            # reconstruction depends on. Matching no row is a silent data loss,
            # not a no-op — say so.
            logger.warning("[conv-store:%s] patch_message matched no row for "
                           "msg_id=%s fields=%s", cid[:8], msg_id,
                           sorted(fields))
        self._invalidate_ctx_cache(cid)
        if patched_line:
            self._notify_bg_transcript_chars(
                cid, self._row_payload_chars(patched_line))
            self._maybe_persist_context_usage_from_patch(cid, patched_line)

    def _maybe_persist_context_usage_from_patch(self, cid: str, line: Dict[str, Any]) -> None:
        source = line.get("source")
        entry = self._context_usage_entry_from_source(source, line.get("ts"))
        if not entry:
            return
        name, usage_entry = entry
        lock = self._get_extras_lock(cid)
        with lock:
            data = self._read_extras(cid)
            self._merge_context_usage_locked(cid, data, name, usage_entry)

    @staticmethod
    def _context_usage_entry_from_source(source: Any, ts: Any = None):
        if not isinstance(source, dict):
            return None
        name = source.get("name") or source.get("agent")
        used = source.get("context_used")
        max_tokens = source.get("context_max")
        if not name or used is None or max_tokens is None:
            return None
        try:
            used_i = int(used)
            max_i = int(max_tokens)
        except (TypeError, ValueError):
            return None
        if max_i <= 0:
            return None
        pct = source.get("context_pct")
        try:
            pct_f = float(pct) if pct is not None else used_i / max_i
        except (TypeError, ValueError):
            pct_f = used_i / max_i
        try:
            ts_f = float(ts) if ts is not None else time.time()
        except (TypeError, ValueError):
            ts_f = time.time()
        return name, {"used": used_i, "max": max_i, "pct": pct_f, "updated_at": ts_f}

    def _merge_context_usage_locked(self, cid: str, data: Dict[str, Any],
                                    name: str, usage_entry: Dict[str, Any]) -> bool:
        usage = dict(data.get("context_usage") or {})
        prev = usage.get(name)
        if isinstance(prev, dict) and float(prev.get("updated_at") or 0) > float(usage_entry.get("updated_at") or 0):
            return False
        usage[name] = usage_entry
        data["context_usage"] = usage
        self._write_extras(cid, data)

        with self._cache_lock:
            if cid in self._cache:
                self._cache[cid]["extra_keys"].add("context_usage")
                self._cache[cid].setdefault("extras", {})["context_usage"] = usage
                self._cache[cid]["updated_at"] = time.time()
        return True

    def _scan_context_usage_from_transcript(self, cid: str,
                                            usage: Dict[str, Any]) -> Tuple[Dict[str, Any], float]:
        """Scan transcript context usage without holding the conv lock."""
        usage = dict(usage or {})
        log = self._transcript_log(cid)
        transcript_mtime = log.latest_mtime()
        if not transcript_mtime:
            return usage, 0.0
        if self._context_usage_repair_mtime.get(cid, 0) >= transcript_mtime:
            return usage, transcript_mtime
        # Incremental: rows already read were merged into extras by an earlier
        # repair, and the repair only ever keeps the newest value per agent.
        # Re-reading the whole transcript here ran on every message_meta and
        # cost 45 s at 670k rows (2026-09-29). Only rows appended since the
        # last read are parsed, and in clear text only lines that carry a
        # context gauge.
        from core.secret_sanitization import strip_secret_runtime_values
        paths = log.iter_paths()
        start_index, start_offset = 0, 0
        position = self._context_usage_repair_pos.get(cid)
        names = [str(path) for path in paths]
        if position and position[0] in names:
            start_index, start_offset = names.index(position[0]), position[1]
        codec = log.codec
        needle = b'"context_used"'
        last = position
        for index in range(start_index, len(paths)):
            path = paths[index]
            offset = start_offset if index == start_index else 0
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                continue
            if len(data) < offset:
                offset = 0  # rewritten shorter: read it again
            end = data.rfind(b"\n") + 1
            if end <= offset:
                last = (str(path), offset)
                continue
            for raw in data[offset:end].split(b"\n"):
                if not raw.strip() or (codec is None and needle not in raw):
                    continue
                try:
                    row = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                line = strip_secret_runtime_values(
                    codec.decode(row) if codec is not None else row)
                entry = self._context_usage_entry_from_source(
                    line.get("source"), line.get("ts"))
                if not entry:
                    continue
                name, usage_entry = entry
                prev = usage.get(name)
                if (not isinstance(prev, dict)
                        or float(prev.get("updated_at") or 0) <= float(usage_entry.get("updated_at") or 0)):
                    usage[name] = usage_entry
            last = (str(path), end)
        if last:
            self._context_usage_repair_pos[cid] = last
        return usage, transcript_mtime

    def _repair_context_usage_from_transcript(self, cid: str,
                                              data: Dict[str, Any]) -> Dict[str, Any]:
        usage = dict(data.get("context_usage") or {})
        usage, transcript_mtime = self._scan_context_usage_from_transcript(
            cid, usage)
        if not transcript_mtime:
            return usage
        self._context_usage_repair_mtime[cid] = transcript_mtime
        if usage != data.get("context_usage"):
            lock = self._get_extras_lock(cid)
            with lock:
                latest = self._merge_hot_metadata_snapshot(
                    cid, self._read_extras(cid))
                latest_usage = dict(latest.get("context_usage") or {})
                for name, usage_entry in usage.items():
                    prev = latest_usage.get(name)
                    if (not isinstance(prev, dict)
                            or float(prev.get("updated_at") or 0) <= float(usage_entry.get("updated_at") or 0)):
                        latest_usage[name] = usage_entry
                usage = latest_usage
                if latest_usage != latest.get("context_usage"):
                    latest["context_usage"] = latest_usage
                    self._write_extras(cid, latest)
                    with self._cache_lock:
                        if cid in self._cache:
                            self._cache[cid]["extra_keys"].add("context_usage")
                            self._cache[cid].setdefault("extras", {})["context_usage"] = usage
                            self._cache[cid]["updated_at"] = time.time()
        return usage
