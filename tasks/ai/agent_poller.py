"""AgentLoopTask mixin — AgentPoller methods

Auto-extracted from tasks/ai/agent_loop.py.
All methods access self (AgentLoopTask instance).
"""
import json
import logging
import os
import re
import threading
import time
from typing import Dict, List


from tasks.ai._agent_poll_checkin import _AgentPollCheckinMixin

logger = logging.getLogger(__name__)

# Conversations whose sidecar pass already ran in this process. Sealing writes
# the sidecar of every new segment, so one catch-up pass per conversation and
# per process is enough; repeating it stat-ed every segment of the heaviest
# conversations and read every sidecar on every tick (2026-10-31: the pass
# held the poller up to 158 s while the GIL was contended).
_MSG_ID_WARMED: set = set()
_MSG_ID_WARM_LOCK = threading.Lock()
# The pass lists every conversation to find the heaviest ones; that listing is
# not free either, so the pass runs at most this often.
_MSG_ID_WARM_INTERVAL_SECONDS = 600.0
_MSG_ID_WARM_LAST = [0.0]

_WATCHDOG_INTERVAL_SECONDS = int(
    os.getenv("PAWFLOW_AGENT_WATCHDOG_INTERVAL_SECONDS", "300") or "300")

# A deferred retry is re-keyed as ``<cid>::pending::<sha1[:8]>``. That suffix
# may be a reason digest; a registered agent can have the same name shape.
_PENDING_DIGEST_RE = re.compile(r"^[0-9a-f]{8}$")


def _task_context_tail(store, entry_key: str) -> List[Dict]:
    """Bounded raw tail of a task sub-conversation without an agent context.

    A task never receives its whole sub-conversation: the agent loop compacts
    whatever it is handed, and this tail is the only raw input it needs.
    """
    from tasks.ai.agent_compaction import COMPACT_TAIL_MESSAGES
    page = store.load_page(entry_key, limit=COMPACT_TAIL_MESSAGES) or {}
    return page.get("messages") or []

# Wake reasons that name their agent without a ``[scheduled:<agent>]`` tag.
_TARGETED_WAKE_REASON_RES = (
    re.compile(r"^\[pending\] wake ([\w.-]+)$"),
    re.compile(r"^\[delegate_reply\] queued result for ([\w.-]+)$"),
)
# A queued-content nudge after the ``[scheduled:<agent>]``/``[loop]`` tag is
# stripped: ``[pending] wake X`` plus every ``[<source>] queued (result)? for
# X`` form ``submit_or_queue`` and the delivery handlers generate. Storing
# these as inbox items duplicated every delivery into an identical ~93-char
# row (the notice even listed the phantom right next to the content it
# announces), eating tokens on every read for nothing.
_NUDGE_REASON_RE = re.compile(
    r"^(?:\[pending\]\s*wake [\w.-]+"
    r"|\[[a-z_]+\] queued (?:result )?for [\w.-]+)$")
_TAGGED_REASON_RE = re.compile(
    r"^(?:(?:\[loop\]\s*)?\[scheduled:[\w.-]+\]\s*|(?:\[loop\]\s*))(.*$)")
# Loop keys whose slash command is still running: a slow command skips the
# ticks that come due meanwhile instead of piling up.
_RUNNING_LOOP_COMMANDS: set = set()
_RUNNING_LOOP_COMMANDS_LOCK = threading.Lock()


def _poll_generation_key(conversation_id: str, agent_name: str) -> str:
    """Return the generation key shared by a poll and its active turn."""
    return f"{conversation_id}:{agent_name}" if agent_name else conversation_id


def _entry_key_kind(conversation_id: str, entry_key: str) -> str:
    """Return the part of a schedule key that follows its conversation id.

    A sub-conversation id already carries a marker (``<parent>::task::<tid>``),
    so its own wakes (``<parent>::task::<tid>::continuation::<h>``) must be
    classified by their suffix, not by a marker of the id they belong to.
    """
    if conversation_id and entry_key.startswith(conversation_id):
        return entry_key[len(conversation_id):]
    return entry_key


def _check_task_limits(task: dict, task_id: str) -> str:
    """Check pre-launch limits. Returns cancel reason or empty string."""
    import time as _t
    # max_reschedules
    _max_rs = task.get("max_reschedules", 0)
    if _max_rs and task.get("reschedule_count", 0) >= _max_rs:
        return f"max_reschedules reached ({_max_rs})"
    # max_total_time
    _max_tt = task.get("max_total_time", 0)
    if _max_tt and task.get("created_at"):
        _elapsed = _t.time() - task["created_at"]
        if _elapsed >= _max_tt:
            return f"max_total_time exceeded ({int(_elapsed)}s >= {_max_tt}s)"
    # max_budget
    _max_b = task.get("max_budget", 0)
    if _max_b and task.get("total_cost", 0) >= _max_b:
        return f"max_budget exceeded (${task['total_cost']} >= ${_max_b})"
    return ""


class AgentPollerMixin(_AgentPollCheckinMixin):
    """Methods extracted from AgentLoopTask."""

    @staticmethod
    def _wake_stores_own_item(reasons: List[str]) -> bool:
        """Whether an external wake is itself data, not just a nudge.

        Timer reminders, boot recovery, continuations and task check-ins
        carry information the inbox must hold. Reasons that only announce
        queued content — bare (``[pending] wake X``) or behind an agent
        tag (``[scheduled:X] [delegate_reply] queued result for X``) —
        reference items that are already unread in the same inbox, so
        their wake rows are not stored. The notice still fires (the
        content's own delivery recorded it) and, for external_agui, the
        raw reason text still pastes fine.
        """
        for reason in reasons or []:
            text = str(reason or "").strip()
            tag = _TAGGED_REASON_RE.match(text)
            if tag:
                text = tag.group(1).strip()
            if _NUDGE_REASON_RE.match(text):
                continue
            return True
        return False

    def _redirect_external_mcp_wake(self, conversation_id: str,
                                    reasons: List[str]) -> bool:
        """Keep autonomous wakes for external_mcp agents out of the LLM loop.

        Returns True when the wake targets a published external agent and was
        handled here: the wake is persisted to the conversation, stored as an
        inbox item for an external_mcp agent, and the inbox notice (the raw
        wake for external_agui) is injected into the client terminal when
        one is registered.
        """
        agent = self._extract_agent_from_reasons(reasons) or ""
        from core.conversation_store import ConversationStore
        if not agent:
            try:
                extra = ConversationStore.instance().get_extra(
                    conversation_id, "active_resources") or {}
                agent = str(extra.get("agent", "") or "")
            except Exception:
                agent = ""
        if not agent:
            return False
        from core.conv_agent_config import get_agent_config
        runtime_kind = str(get_agent_config(
            conversation_id, agent).get("runtime_kind") or "llm")
        if runtime_kind == "workflow":
            # WP1 owns the fail-closed start boundary. WP3 will turn this into
            # a PreparedAgentTurn and submit the workflow coordinator; until
            # then a scheduled wake must never fall through to AgentLoopTask.
            from core.agent_runtime_router import (
                AgentRuntimeRouter,
                AgentRuntimeRoutingError,
            )
            try:
                AgentRuntimeRouter.instance().resolve(conversation_id, agent)
                code = "workflow_coordinator_unavailable"
            except AgentRuntimeRoutingError as exc:
                code = exc.code
            logger.warning(
                "[poller] refusing workflow wake for %s/%s: %s",
                conversation_id[:8], agent, code)
            return True
        if runtime_kind not in {"external_mcp", "external_agui"}:
            return False

        content = (
            "[System: Scheduled wake-up. "
            + "; ".join(reasons or ["scheduled recheck"])
            + "]"
        )
        try:
            meta = ConversationStore.instance().get_metadata(conversation_id)
            user_id = meta["user_id"] if meta else ""
        except Exception:
            user_id = ""
        message = self._persist_scheduled_wakeup(
            conversation_id, agent, content, user_id)
        prompt, newest = content, 0
        if runtime_kind == "external_mcp":
            # The wake reaches a published MCP agent like any agent: as an
            # inbox item behind an imperative notice, read with read_inbox.
            # Injecting the raw wake made the client poll get_context_updates.
            # A pure content nudge ("[pending] wake X", "[delegate_reply]
            # queued result for X") stores no item of its own: the content it
            # announces is already unread in the same inbox and the notice
            # lists it — storing the nudge only piled identical 93-char
            # items, six per offline client, into every notice.
            from core import agent_inbox
            if self._wake_stores_own_item(reasons):
                agent_inbox.enqueue_item(
                    conversation_id, agent, dict(message),
                    "scheduled_wakeup", "scheduler")
            # One outstanding notice at a time: while an announced item is
            # still unread the agent is busy and its next read_inbox returns
            # everything that arrived since. Re-announcing on every arrival
            # pasted a notice one line longer per message (20 notices for 20
            # delegate messages into one busy Agy terminal).
            notice, newest = agent_inbox.peek_notice(
                conversation_id, agent, only_new=True)
            if not notice:
                logger.info(
                    "[poller] %s/%s: inbox notice still unread, no re-announce",
                    conversation_id[:8], agent)
                return True
            prompt = notice
        from services.external_agent_runtime_router import route_external_agent_prompt
        _kind, routed = route_external_agent_prompt(
            conversation_id, agent, prompt, message["msg_id"], channel="web")
        if routed is True and newest:
            from core import agent_inbox
            agent_inbox.record_notice(conversation_id, agent, newest)
        if routed is True:
            logger.info(
                "[poller] Routed %s wake "
                "%s/%s", _kind, conversation_id[:8], agent)
        else:
            logger.warning(
                "[poller] %s wake for %s/%s has no reachable runtime; "
                "prompt remains persisted", _kind, conversation_id[:8], agent)
        return True


    def _scheduled_entry_target(self, conversation_id: str,
                                entry: dict) -> str:
        """Return the agent a due entry is addressed to ("" when generic).

        The target comes from a tagged reason, from the reason forms the
        ``wake_agent`` callers use, or from the stable ``::pending::<agent>``
        key. A digest suffix left by an earlier deferral is not an agent.
        """
        reason = entry.get("reason", "") or ""
        key = entry.get("key", "") or ""
        agent = self._extract_agent_from_reasons([reason]) or ""
        if not agent:
            for pattern in _TARGETED_WAKE_REASON_RES:
                match = pattern.match(reason)
                if match:
                    agent = match.group(1)
                    break
            # wake_agent labels an empty agent name "default".
            if agent == "default":
                agent = ""
        pending_prefix = f"{conversation_id}::pending::"
        key_only_digest = False
        if not agent and key.startswith(pending_prefix):
            suffix = key[len(pending_prefix):]
            if suffix:
                agent = suffix
                key_only_digest = bool(_PENDING_DIGEST_RE.match(suffix))
        if not agent:
            return ""
        # Pending keys carry the lowercased name; active-turn keys and agent
        # configs use the roster's canonical spelling.
        try:
            from core.conv_agent_config import resolve_agent_config_entry
            _src, canonical, _cfg = resolve_agent_config_entry(
                conversation_id, agent)
            if canonical:
                return canonical
        except Exception:
            logger.debug("poller target canonicalization failed", exc_info=True)
        # A known roster member wins over the historical digest convention.
        return "" if key_only_digest else agent

    def _agent_turn_active(self, conversation_id: str, agent: str) -> bool:
        """True while `agent` owns a turn or context in this conversation."""
        key = f"{conversation_id}:{agent}"
        needle = key.lower()
        with self._active_contexts_lock:
            if key in self._active_turns or key in self._active_contexts:
                return True
            return (any(k.lower() == needle for k in self._active_turns)
                    or any(k.lower() == needle for k in self._active_contexts))

    def _tag_reason_for_agent(self, agent: str, reason: str) -> str:
        """Make the wake's target explicit for the poll context builder."""
        if not agent or self._extract_agent_from_reasons([reason]):
            return reason
        return f"[scheduled:{agent}] {reason}"

    @staticmethod
    def _loop_command_text(entry: dict) -> str:
        """Return the slash command a recurring loop runs ("" for a prompt)."""
        if not entry.get("recurring"):
            return ""
        prompt = (entry.get("prompt") or "").strip()
        return prompt if prompt.startswith("/") else ""

    def _start_loop_commands(self, entries: List[dict]) -> None:
        """Run each claimed command-loop tick off the poll thread."""
        for entry in entries:
            key = entry.get("key") or entry["conversation_id"]
            with _RUNNING_LOOP_COMMANDS_LOCK:
                if key in _RUNNING_LOOP_COMMANDS:
                    logger.info("[poller] Loop %s skipped: previous command "
                                "still running", key)
                    continue
                _RUNNING_LOOP_COMMANDS.add(key)
            threading.Thread(
                target=self._run_loop_command, args=(entry,), daemon=True,
                name=f"loop-cmd-{entry['conversation_id'][:8]}",
            ).start()

    def _run_loop_command(self, entry: dict) -> None:
        """Run one loop tick's slash command through the unified dispatcher.

        The command runs as the loop owner, exactly as if typed in the chat,
        and its rendered result is shown to the conversation as a notification.
        """
        cid = entry["conversation_id"]
        key = entry.get("key") or cid
        command = self._loop_command_text(entry)
        try:
            user_id = entry.get("user_id") or ""
            if not user_id:
                raise ValueError(f"loop {key} has no owner")
            from core import FlowFile
            from core.conversation_store import ConversationStore
            from tasks.ai.actions._command_result import format_command_payload
            extra = ConversationStore.instance().get_extra(
                cid, "active_resources") or {}
            body = {
                "action": "command",
                "text": command,
                "conversation_id": cid,
                "agent_name": str(extra.get("agent", "") or ""),
                "_inline_response": True,
            }
            ff = FlowFile(content=json.dumps(body, ensure_ascii=False).encode("utf-8"))
            ff.set_attribute("http.auth.principal", user_id)
            ff.set_attribute("conversation_id", cid)
            logger.info("[poller] Loop %s running %s", key, command)
            outputs = self.execute(ff)
            out = outputs[0] if outputs else ff
            raw = out.get_content().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
            display = payload.get("display") if isinstance(payload, dict) else ""
            text = display or format_command_payload(payload)
        except Exception as exc:
            logger.exception("[poller] Loop %s command %s failed", key, command)
            text = f"Error: {exc}"
        finally:
            with _RUNNING_LOOP_COMMANDS_LOCK:
                _RUNNING_LOOP_COMMANDS.discard(key)
        try:
            import uuid
            from core.conversation_event_bus import ConversationEventBus
            ConversationEventBus.instance().publish_event(cid, "notification", {
                "msg_id": uuid.uuid4().hex[:12],
                "content": f"[loop] {command}\n{text}",
                "agent": "",
                "status": "proactive",
                "ts": time.time(),
            })
        except Exception:
            logger.debug("loop command notification failed", exc_info=True)


    def _poll_conversations(self, interval: int) -> None:
        """Background poller: periodically check active conversations for pending work.

        For each eligible conversation (has an SSE subscriber, not currently being
        processed, last message was from assistant with tool usage), re-run the
        agent loop with a check-in prompt.
        """

        logger.info(f"Agent poller running (interval={interval}s)")

        # On startup: reschedule any active tasks that have no pending schedule
        try:
            self._reschedule_active_tasks()
        except Exception as e:
            logger.warning(f"Failed to reschedule active tasks on startup: {e}")

        while not self._poller_stop.is_set():
            # Wait for interval OR immediate wake signal
            self._poller_wake.wait(timeout=interval)
            self._poller_wake.clear()
            if self._poller_stop.is_set():
                break
            try:
                _t0 = time.time()
                self._poll_once()
                _dt = time.time() - _t0
                if _dt > 0.05:
                    logger.warning(f"[poller] _poll_once took {_dt*1000:.0f}ms")
            except Exception as e:
                logger.error(f"Agent poller error: {e}", exc_info=True)


    def _maybe_cleanup_checkpoints_async(self) -> None:
        now = time.time()
        last_cleanup = getattr(self, '_last_checkpoint_cleanup', 0)
        if now - last_cleanup <= 86400:  # 24h
            return
        if getattr(self, '_checkpoint_cleanup_running', False):
            return
        self._last_checkpoint_cleanup = now
        self._checkpoint_cleanup_running = True

        def _worker() -> None:
            try:
                from core.checkpoint import CheckpointManager
                started = time.monotonic()
                cleaned = CheckpointManager.cleanup_old(30)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                if cleaned:
                    logger.info(
                        "[checkpoint] cleaned %d old checkpoint(s) in %.1fms",
                        cleaned, elapsed_ms)
                elif elapsed_ms >= 50.0:
                    logger.info(
                        "[checkpoint] cleanup checked old checkpoints in %.1fms",
                        elapsed_ms)
            except Exception as exc:
                logger.debug(f"[checkpoint] cleanup failed: {exc}")
            finally:
                self._checkpoint_cleanup_running = False

        threading.Thread(
            target=_worker,
            daemon=True,
            name="agent-poller-checkpoint-cleanup",
        ).start()

    def _warm_msg_id_sidecars(self) -> None:
        """Build the msg_id sidecars of the heaviest conversations, in background.

        A sealed segment gets its sidecar when it seals, so only logs written
        before that existed need this catch-up. Locating an old row without a
        sidecar means reading the segment, which is how one patch came to read
        4,075 ms of transcript under the conversation lock (2026-10-30).

        Every stream a patch searches is covered -- transcript, shared context
        and each agent context: shared.jsonl alone cost 1.3-4.3 s per patch
        while only the transcript had sidecars (2026-10-31). The poller only
        picks the conversations; listing segments and checking sidecars run on
        the builder thread, once per conversation per process.
        """
        from core.conversation_store import ConversationStore

        now = time.monotonic()
        with _MSG_ID_WARM_LOCK:
            if (_MSG_ID_WARM_LAST[0]
                    and now - _MSG_ID_WARM_LAST[0] < _MSG_ID_WARM_INTERVAL_SECONDS):
                return
            _MSG_ID_WARM_LAST[0] = now
        store = ConversationStore.instance()
        try:
            conversations = store.list_conversations() or []
        except Exception as _list_err:
            logger.debug(f"[msg-id-sidecar] list failed: {_list_err}")
            return
        heaviest = sorted(
            (c for c in conversations if isinstance(c, dict)),
            key=lambda c: int(c.get("message_count") or 0),
            reverse=True)[:3]
        for conv in heaviest:
            cid = conv.get("conversation_id")
            if not cid:
                continue
            # One pass per conversation per process: a finished pass must not
            # be restarted, and two passes must not overlap.
            with _MSG_ID_WARM_LOCK:
                if cid in _MSG_ID_WARMED:
                    continue
                _MSG_ID_WARMED.add(cid)

            def _build(conv_id=cid) -> None:
                built = 0
                try:
                    streams = store._patch_stream_paths(conv_id)
                except OSError:
                    logger.debug("[msg-id-sidecar] %s unreadable",
                                 str(conv_id)[:8], exc_info=True)
                    return
                for stream in streams:
                    seg_log = store._content_seg(conv_id, stream)
                    if not seg_log.exists():
                        continue
                    try:
                        # The open tail segment is left out: it still grows,
                        # and a patch reads the tail directly anyway.
                        paths = (seg_log._segment_paths() or [])[:-1]
                    except Exception:
                        logger.debug("[msg-id-sidecar] %s unreadable",
                                     seg_log.segment_dir, exc_info=True)
                        continue
                    for path in paths:
                        if seg_log._msg_id_sidecar_valid(path):
                            continue
                        try:
                            built += int(seg_log.build_msg_id_sidecar(path))
                        except Exception:
                            logger.debug(
                                "[msg-id-sidecar] build failed %s", path.name,
                                exc_info=True)
                if built:
                    logger.info("[msg-id-sidecar] built %d sidecar(s) for %s",
                                built, str(conv_id)[:8])

            try:
                threading.Thread(target=_build, daemon=True,
                                 name=f"msg-id-sidecar-{str(cid)[:8]}").start()
            except RuntimeError:
                logger.debug("[msg-id-sidecar] could not start builder",
                             exc_info=True)

    def _poll_once(self) -> None:
        """Single poll iteration: check scheduled rechecks and active conversations."""
        from core.conversation_event_bus import ConversationEventBus
        from core.conversation_store import ConversationStore
        from core.poll_scheduler import PollScheduler

        bus = ConversationEventBus.instance()
        store = ConversationStore.instance()
        scheduler = PollScheduler.instance()
        _pt0 = time.time()

        # Locating a patched row without a sidecar means reading its segment,
        # which is what put 4,075 ms of transcript under the conversation lock
        # per patch (2026-10-30). Sealing writes sidecars from now on; this is
        # the catch-up for logs written before that, on background threads.
        try:
            self._warm_msg_id_sidecars()
        except Exception as _sidecar_err:
            logger.debug(f"[msg-id-sidecar] warm failed: {_sidecar_err}")

        # Checkpoint cleanup scans FileStore metadata and can be slow on a warm
        # workspace. Schedule it from the poller, but never run it inline with
        # user wake-up decisions.
        try:
            self._maybe_cleanup_checkpoints_async()
        except Exception as _cp_err:
            logger.debug(f"[checkpoint] cleanup schedule failed: {_cp_err}")

        _dt_ckpt = time.time() - _pt0
        if _dt_ckpt > 0.05:
            logger.warning(f"[poller-timing] checkpoint: {_dt_ckpt*1000:.0f}ms")
        _pt1 = time.time()
        _pt1 = time.time()
        # Watchdog scans every conversation, so it must not run on every
        # poll tick while the server is idle. Startup reschedule already
        # covers restart recovery; this periodic pass repairs rare races.
        _now_watchdog = time.time()
        _last_task_watchdog = getattr(self, "_last_task_watchdog", 0)
        if _now_watchdog - _last_task_watchdog >= _WATCHDOG_INTERVAL_SECONDS:
            self._last_task_watchdog = _now_watchdog
            try:
                self._ensure_tasks_scheduled()
            except Exception as _wt_err:
                logger.warning(f"Task watchdog failed: {_wt_err}")

        _dt_tasks = time.time() - _pt1
        if _dt_tasks > 0.05:
            logger.warning(f"[poller-timing] ensure_tasks: {_dt_tasks*1000:.0f}ms")
        _pt2 = time.time()
        _last_thought_watchdog = getattr(self, "_last_thought_watchdog", 0)
        if _now_watchdog - _last_thought_watchdog >= _WATCHDOG_INTERVAL_SECONDS:
            self._last_thought_watchdog = _now_watchdog
            try:
                self._ensure_thoughts_scheduled()
            except Exception as _wt_err:
                logger.warning(f"Thought watchdog failed: {_wt_err}")

        _dt_thoughts = time.time() - _pt2
        if _dt_thoughts > 0.05:
            logger.warning(f"[poller-timing] ensure_thoughts: {_dt_thoughts*1000:.0f}ms")
        # Collect conversations to poll from two sources:
        # 1. Scheduled rechecks that are due (persistent, works without SSE)
        # 2. Active SSE conversations with cooldown expired (legacy behavior)
        to_poll: set[str] = set()

        # Source 1: PollScheduler — persistent scheduled rechecks
        # Map cid -> list of reasons for scheduled wakeups (non-thought)
        scheduled_reasons: Dict[str, List[str]] = {}
        # Keep the consumed entries until their wake is delivered or deferred.
        # Being active does not mean an agent has received a due continuation.
        scheduled_entries: Dict[str, List[Dict]] = {}
        # Thought entries are processed individually (each agent gets its own loop)
        thought_entries: List[Dict] = []
        # Loops whose prompt is a /command run that command, not an agent turn.
        command_entries: List[Dict] = []
        due_entries = scheduler.get_due()
        for entry in due_entries:
            cid = entry["conversation_id"]
            entry_key = entry.get("key", cid)
            kind = _entry_key_kind(cid, entry_key)
            reason = entry.get("reason", "scheduled recheck")

            if self._loop_command_text(entry):
                command_entries.append(entry)
                continue

            if "::thought::" in kind:
                # Thoughts are never blocked — they can arrive anytime
                thought_entries.append(entry)
                continue

            if "::task::" in kind or "::task_verify::" in kind:
                thought_entries.append(entry)
                continue

            if "::recheck::" in kind:
                thought_entries.append(entry)
                continue

            if "::plan::" in kind or "::plan_verify::" in kind:
                thought_entries.append(entry)
                continue

            # Generic scheduled recheck (user-requested via /schedule)
            logger.info(f"[poller] Scheduled recheck due for {cid[:8]}: {reason}")
            to_poll.add(cid)
            scheduled_reasons.setdefault(cid, []).append(reason)
            scheduled_entries.setdefault(cid, []).append(entry)

        # Source 2 removed: all autonomous wake-ups go through PollScheduler
        # with agent-qualified keys (::thought::, ::task::, ::recheck::).
        # No more SSE cooldown guessing.

        if command_entries:
            # Claiming honours a cancel (/loop stop) that raced this poll.
            self._start_loop_commands(scheduler.claim_due(command_entries))

        if not to_poll and not thought_entries:
            return

        # Process non-thought polls (grouped by conversation, one at a time)
        for conversation_id in to_poll:
            # Skip if already being processed — but reschedule so we don't lose it.
            # Pending/preempt rescue wakes can become due while the current turn is
            # still cleaning up. Dropping generic reasons here loses the user
            # message until another event happens.
            entries = scheduled_entries.get(conversation_id, [])
            # Targets are resolved before taking the lock: this may read the
            # conversation store.
            entry_targets = [
                self._scheduled_entry_target(conversation_id, entry)
                for entry in entries
            ]
            from core import agent_inbox
            eligible = []
            for entry, target in zip(entries, entry_targets):
                reason = entry.get("reason") or ""
                nudge = ("::pending::" in (entry.get("key") or "")
                         and "[continuation]" not in reason
                         and not reason.startswith(("[scheduled:", "[loop] ")))
                if target and nudge:
                    if not agent_inbox.has_wakeable_work(conversation_id, target):
                        # A notice can be read while its wake waits for the
                        # active turn. Claim only this stale entry's identity.
                        scheduler.claim_due([entry])
                        continue
                eligible.append((entry, target))
            entries = [entry for entry, _ in eligible]
            entry_targets = [target for _, target in eligible]
            retries = []
            active_wakes = []
            with self._active_lock:
                conversation_active = conversation_id in self._active_conversations
                deferred_entries = []  # (target_agent, entry)
                runnable = []  # (target_agent, entry)
                for entry, target_agent in zip(entries, entry_targets):
                    entry_key = entry.get("key", "") or ""
                    reason = entry.get("reason", "") or ""
                    if not self._is_context_op_free(conversation_id,
                                                    target_agent):
                        # A compact/rebuild owns this context. Its cleanup
                        # deletes the CLI session dir a turn started now
                        # would be spawning into. Retry once it is released.
                        deferred_entries.append((target_agent, entry))
                        continue
                    target_is_active = bool(target_agent) and (
                        self._agent_turn_active(conversation_id, target_agent))
                    if ((target_agent and not target_is_active)
                            or (not target_agent and not conversation_active)):
                        # Targeted work follows its agent's activity, even
                        # when the entire conversation is idle. Untargeted
                        # work still waits for the conversation to be idle.
                        runnable.append((target_agent, entry))
                        continue
                    if target_agent and ("::continuation::" in entry_key
                                         or "[continuation]" in reason
                                         or reason.startswith(("[scheduled:", "[loop] "))):
                        # Explicit reminders carry work, unlike pending-queue
                        # nudges. Deliver their plan to the active agent once.
                        active_wakes.append((target_agent, entry))
                        continue
                    deferred_entries.append((target_agent, entry))
                for target_agent, entry in deferred_entries:
                    r = entry.get("reason", "") or "[pending] active retry"
                    entry_key = entry.get("key", "") or ""
                    if target_agent and entry_key:
                        # The target is still busy: keep the entry's own
                        # key so the retry stays addressed to that agent.
                        key = entry_key
                    else:
                        _tid_m = re.search(r'\[agent_task:(t_\w+)\]', r)
                        if _tid_m:
                            key = f"{conversation_id}::task::{_tid_m.group(1)}"
                        else:
                            import hashlib as _hashlib_resched
                            digest = _hashlib_resched.sha1(
                                r.encode('utf-8', 'ignore'),
                                usedforsecurity=False,
                            ).hexdigest()[:8]
                            key = f"{conversation_id}::pending::{digest}"
                    retries.append((entry, key, 10))
                # One poll wake runs one agent. Other targets due in the
                # same pass are held for the next pass instead of being
                # folded into the first agent's wake and lost.
                held = []
                if runnable:
                    wake_agent = runnable[0][0]
                    run_entries = [e for t, e in runnable if t == wake_agent]
                    held = [(t, e) for t, e in runnable if t != wake_agent]
                    retries.extend(
                        (entry, entry.get("key") or conversation_id, 0)
                        for _, entry in held)
                    scheduled_entries[conversation_id] = run_entries
                    scheduled_reasons[conversation_id] = [
                        self._tag_reason_for_agent(
                            wake_agent, self._scheduled_entry_reason(entry))
                        for entry in run_entries
                    ]

            for target_agent, entry in active_wakes:
                try:
                    self._queue_active_scheduled_wakeup(
                        conversation_id, target_agent, entry)
                except Exception:
                    logger.exception("[poller] active wake delivery failed for %s/%s",
                                     conversation_id[:8], target_agent)
                    retries.append((entry, entry.get("key") or conversation_id, 10))

            # File I/O must never hold the global activity lock. The scheduler
            # validates the consumed-entry claims against intervening cancels.
            if retries:
                scheduler.reschedule_due(retries)
            if held and getattr(self, "_poller_wake", None) is not None:
                self._poller_wake.set()
            if not runnable:
                continue

            # Only existence matters: the woken agent rebuilds its own
            # context, and a shared transcript can hold gigabytes that this
            # single poll thread would otherwise read for every due wake.
            if not store.exists(conversation_id):
                continue

            # History loading may race cancellation/replacement. Begin delivery
            # atomically before the first visible write or external handoff.
            run_entries = scheduler.claim_due(scheduled_entries[conversation_id])
            if not run_entries:
                continue
            scheduled_reasons[conversation_id] = [
                self._tag_reason_for_agent(
                    wake_agent, self._scheduled_entry_reason(entry))
                for entry in run_entries
            ]

            # An external_mcp agent is operated by its published client; its
            # wakes must never run through the internal LLM loop.
            if self._redirect_external_mcp_wake(
                    conversation_id, scheduled_reasons.get(conversation_id, [])):
                continue

            logger.info(f"[poller] Waking up conversation {conversation_id[:8]}")

            # Mark as active
            with self._active_lock:
                self._active_conversations[conversation_id] = self._active_conversations.get(conversation_id, 0) + 1

            # Build context and run agent loop
            try:
                reasons = scheduled_reasons.get(conversation_id, [])
                ctx = self._build_poll_context(conversation_id, [],
                                               scheduled_reasons=reasons)
                if ctx is None:
                    with self._active_lock:
                        rc = self._active_conversations.get(conversation_id, 1) - 1
                        if rc <= 0:
                            self._active_conversations.pop(conversation_id, None)
                        else:
                            self._active_conversations[conversation_id] = rc
                    continue
                _gen_key = _poll_generation_key(
                    conversation_id, ctx.get("active_agent_name", "") or "")
                with self._conv_gen_lock:
                    gen = self._conv_generation.get(_gen_key, 0) + 1
                    self._conv_generation[_gen_key] = gen
                ctx["_generation"] = gen
                ctx["_gen_key"] = _gen_key

                # _active_contexts is managed by _run_agent_loop (push/pop in finally)
                bus.publish_event(conversation_id, "thinking", {
                    "iteration": 0,
                    "poll": True,
                })

                thread = threading.Thread(
                    target=self._streaming_agent_loop,
                    args=(ctx, conversation_id, bus),
                    daemon=True,
                    name=f"agent-poll-{conversation_id[:8]}",
                )
                thread.start()
            except Exception as e:
                logger.error(f"[poller] Failed to wake {conversation_id[:8]}: {e}")
                with self._active_lock:
                    rc = self._active_conversations.get(conversation_id, 1) - 1
                    if rc <= 0:
                        self._active_conversations.pop(conversation_id, None)
                    else:
                        self._active_conversations[conversation_id] = rc

        # Process thought entries individually (each agent gets its own loop)
        for entry in thought_entries:
            cid = entry["conversation_id"]
            entry_key = entry.get("key", cid)
            reason = entry.get("reason", "scheduled recheck")
            _kind = _entry_key_kind(cid, entry_key)
            _is_task = "::task::" in _kind
            _is_task_verify = "::task_verify::" in _kind
            _is_task_context = _is_task or _is_task_verify
            _task_id_tmp = ""
            _task_data_tmp = {}
            _task_context_agent = ""

            # For task sub-conversations, load from the sub-conv
            if _is_task_context:
                _task_id_tmp = entry_key.rsplit("::", 1)[-1]
                _all_tasks_tmp = store.get_extra(cid, "agent_tasks") or {}
                _task_data_tmp = _all_tasks_tmp.get(_task_id_tmp, {})
                if _is_task_verify:
                    _task_context_agent = (
                        _task_data_tmp.get("verifier", "")
                        or self._extract_agent_from_reasons([reason])
                        or _task_data_tmp.get("agent", "")
                    )
                else:
                    _task_context_agent = _task_data_tmp.get("agent", "")
                try:
                    _task_ctx_data = (store.load_agent_context(entry_key, _task_context_agent)
                                      if _task_context_agent else None)
                except ValueError:
                    _task_ctx_data = None
                try:
                    messages_data = (_task_ctx_data if _task_ctx_data is not None
                                     else _task_context_tail(store, entry_key))
                except ValueError:
                    messages_data = []
                if messages_data:
                    # Subsequent iteration. Interactive tasks must not receive
                    # a bare "continue" because it can be mistaken for user data.
                    import uuid as _poll_uuid
                    from core.conversation_writer import ConversationWriter
                    from core.llm_client import stamp_message
                    _continue_content = "continue"
                    if _task_data_tmp.get("interactive"):
                        _continue_content = (
                            "[System: Scheduled task wake-up. No new user message "
                            "was provided. Continue only if the task can progress "
                            "without user input. If you are waiting for the user, "
                            "report that you are still waiting and do not invent "
                            "the missing answer.]"
                        )
                    _continue_msg = stamp_message({
                        "role": "user", "content": _continue_content,
                        "source": ({"type": "user", "target_agent": _task_context_agent}
                                   if _task_context_agent else {"type": "context"}),
                        "msg_id": _poll_uuid.uuid4().hex[:12]}, entry_key)
                    ConversationWriter.for_conversation(entry_key).enqueue_message(
                        _continue_msg,
                        wait=True)
                    if _task_ctx_data is not None and _task_context_agent:
                        messages_data = list(_task_ctx_data) + [_continue_msg]
                        store.save_agent_context(
                            entry_key, _task_context_agent, messages_data)
                    else:
                        messages_data = _task_context_tail(store, entry_key)
                if not messages_data:
                    # First iteration — sub-conv doesn't exist yet.
                    if _is_task_verify:
                        _task_prompt = "[System: Task verification context initialized.]"
                    else:
                        _task_prompt = _task_data_tmp.get("task", "") or _task_data_tmp.get("prompt", "") or reason
                    # Inject task prompt as a normal user message
                    # (as if the human owner sent it directly)
                    _meta_tmp = store.get_metadata(cid)
                    if not _meta_tmp or not _meta_tmp.get("user_id"):
                        # The parent conversation is gone: nothing to run the
                        # task in. One stale entry must not abort the pass.
                        logger.warning(
                            "[poller] Dropping task wake %s: parent conversation "
                            "%s has no owner metadata", entry_key, cid[:8])
                        continue
                    _uid_tmp = _meta_tmp["user_id"]
                    import uuid as _poll_uuid
                    from core.llm_client import stamp_message
                    messages_data = [stamp_message({
                        "role": "user", "content": _task_prompt,
                        "source": ({"type": "user", "target_agent": _task_context_agent}
                                   if _task_context_agent else {"type": "context"}),
                        "msg_id": _poll_uuid.uuid4().hex[:12]}, entry_key)]
                    store.save(entry_key, messages_data, user_id=_uid_tmp)
                    # Set permission_mode on sub-conv if auto_allow
                    if _task_data_tmp.get("auto_allow"):
                        store.set_extra(entry_key, "permission_mode", "auto")
            elif store.exists(cid):
                # Thought and recheck wakes rebuild the agent's own context.
                messages_data = []
            else:
                continue
            if _is_task_context and not messages_data:
                continue

            # Extract agent name from key
            if _is_task_context:
                _task_id = entry_key.rsplit("::", 1)[-1]
                _all_tasks = store.get_extra(cid, "agent_tasks") or {}
                _task_entry = _all_tasks.get(_task_id, {})
                if _is_task_verify:
                    _thought_agent = _task_context_agent or _task_entry.get("verifier", "") or _task_entry.get("agent", "")
                else:
                    _thought_agent = _task_entry.get("agent", "")
                # Skip cancelled/completed/failed tasks
                _task_status = _task_entry.get("status", "")
                if _task_status in ("cancelled", "completed", "failed"):
                    logger.info("[poller] Skipping task %s — status=%s", _task_id, _task_status)
                    with self._active_lock:
                        self._active_thoughts.discard(entry_key)
                    continue
                if _is_task:
                    # ── Pre-launch limit checks ──
                    _cancel_reason = _check_task_limits(_task_entry, _task_id)
                    if _cancel_reason:
                        logger.info("[poller] Cancelling task %s — %s", _task_id, _cancel_reason)
                        _task_entry["status"] = "cancelled"
                        _task_entry["cancel_reason"] = _cancel_reason
                        _all_tasks[_task_id] = _task_entry
                        store.set_extra(cid, "agent_tasks", _all_tasks)
                        bus.publish_event(cid, "task_stopped", {
                            "task_id": _task_id, "agent_name": _thought_agent,
                            "reason": _cancel_reason, "force": True})
                        try:
                            from core.task_lifecycle import cleanup_agent_task_context
                            cleanup_agent_task_context(
                                cid, _task_id, _thought_agent, store,
                                clear_runtime=True, reason="task_limit_cancel")
                        except Exception:
                            logger.debug("task limit cleanup failed", exc_info=True)
                        with self._active_lock:
                            self._active_thoughts.discard(entry_key)
                        continue
                    # ── Increment reschedule_count (only real task runs, not verification) ──
                    _task_entry["reschedule_count"] = _task_entry.get("reschedule_count", 0) + 1
                    _all_tasks[_task_id] = _task_entry
                    store.set_extra(cid, "agent_tasks", _all_tasks)
            elif "::" in entry_key:
                # Thought key: conv::thought::agent_name
                _thought_agent = entry_key.rsplit("::", 1)[-1]
            else:
                # Resolve from active_resources
                _ar = store.get_extra(cid, "active_resources") or {}
                _thought_agent = _ar.get("agent", "")

            if not _thought_agent:
                logger.error(f"[BUG] Poller entry '{entry_key}' has no agent name! "
                             f"reason={reason}, conv={cid[:8]}. "
                             f"This should never happen — a schedule was created without agent.")
                with self._active_lock:
                    self._active_thoughts.discard(entry_key)
                continue

            # Validate agent exists — never spawn a phantom agent
            if "::plan::" in entry_key or "::plan_verify::" in entry_key:
                try:
                    from core.resource_store import ResourceStore as _RS_chk
                    _meta_chk = store.get_metadata(cid)
                    _uid_chk = _meta_chk["user_id"] if _meta_chk else ""
                    _adef_chk = _RS_chk.instance().get_any(
                        "agent", _thought_agent, _uid_chk,
                        conversation_id=cid)
                    if not _adef_chk:
                        logger.error(
                            f"[plan] Agent '{_thought_agent}' not found in "
                            f"ResourceStore for entry '{entry_key}'. "
                            f"Refusing to spawn — would fallback on default LLM.")
                        with self._active_lock:
                            self._active_thoughts.discard(entry_key)
                        continue
                except Exception as _e_chk:
                    logger.error(f"[plan] Failed to validate agent '{_thought_agent}': {_e_chk}")
                    with self._active_lock:
                        self._active_thoughts.discard(entry_key)
                    continue

            # Skip if this agent already has a thought running
            with self._active_lock:
                if entry_key in self._active_thoughts:
                    logger.info(f"[poller] Skipping thought {entry_key} — already running")
                    continue
                self._active_thoughts.add(entry_key)

            logger.info(f"[poller] Waking thought {entry_key} (agent={_thought_agent})")
            bus.publish_event(cid, "thought_firing", {"agent": _thought_agent})

            # Each thought agent gets its own gen_key so multiple thoughts
            # on the same conversation don't invalidate each other.
            _thought_gen_key = entry_key  # e.g. "conv_id::thought::grok"
            with self._conv_gen_lock:
                gen = self._conv_generation.get(_thought_gen_key, 0) + 1
                self._conv_generation[_thought_gen_key] = gen

            # Mark as active (but NOT user-active — won't block other thoughts)
            with self._active_lock:
                self._active_conversations[cid] = self._active_conversations.get(cid, 0) + 1

            try:
                # Build context using parent cid for metadata/user_id, but with
                # the isolated task or task-verification messages.
                ctx = self._build_poll_context(cid, messages_data,
                                               scheduled_reasons=[reason],
                                               skip_agent_context=_is_task_context,
                                               preloaded_conversation_id=entry_key if _is_task_context else "",
                                               independent_context=_is_task_context)
                # For task sub-conversations, override the conversation_id so
                # messages are persisted in the sub-conv, not the parent.
                if _is_task_context and ctx:
                    ctx["conversation_id"] = entry_key
                    # Don't resume parent's Claude Code session
                    ctx["_claude_has_session"] = False
                    # Track iteration number for transcript grouping (reschedule_count = iteration number)
                    if _is_task:
                        ctx["_task_iteration"] = _task_entry.get("reschedule_count", 0) if _task_entry else 0
                    ctx["_independent_context"] = True
                if ctx is None:
                    with self._active_lock:
                        rc = self._active_conversations.get(cid, 1) - 1
                        if rc <= 0:
                            self._active_conversations.pop(cid, None)
                        else:
                            self._active_conversations[cid] = rc
                        self._active_thoughts.discard(entry_key)
                    continue
                ctx["_generation"] = gen
                ctx["_gen_key"] = _thought_gen_key
                ctx["_thought_key"] = entry_key

                # _active_contexts is managed by _run_agent_loop (push/pop in finally)
                _thinking_evt = {
                    "iteration": 0,
                    "poll": True,
                    "agent_name": _thought_agent,
                }
                # Include task_id + iteration so the UI creates the right task block
                if _is_task:
                    _thinking_evt["task_id"] = _task_id
                    _thinking_evt["task_iteration"] = _task_entry.get("reschedule_count", 0) if _task_entry else 0
                bus.publish_event(cid, "thinking", _thinking_evt)

                # For task entries, use the sub-conversation ID so messages are
                # persisted in the isolated task or verification context.
                _loop_cid = entry_key if _is_task_context else cid
                # But publish events on the parent conv so webchat sees them
                if _is_task_context:
                    ctx["_event_cid"] = cid
                thread = threading.Thread(
                    target=self._streaming_agent_loop,
                    args=(ctx, _loop_cid, bus),
                    daemon=True,
                    name=f"agent-thought-{entry_key[-16:]}",
                )
                thread.start()

                # Task timeout watchdog
                if _is_task:
                    _task_timeout = (_task_entry or {}).get("timeout", 0)
                    if _task_timeout and _task_timeout > 0:
                        _wdog_tid = _task_id
                        _wdog_agent = _thought_agent
                        _wdog_cid = cid
                        _wdog_thread = thread
                        def _timeout_watchdog():
                            _wdog_thread.join(timeout=_task_timeout)
                            if _wdog_thread.is_alive():
                                logger.warning("[task:%s] timeout after %ds, interrupting",
                                              _wdog_tid, _task_timeout)
                                from tasks.ai.actions.scheduling import _kill_running_task_agent
                                _kill_running_task_agent(
                                    self, _wdog_cid, _wdog_tid, _wdog_agent, force=False)
                        threading.Thread(
                            target=_timeout_watchdog, daemon=True,
                            name=f"task-timeout-{_wdog_tid}",
                        ).start()
            except Exception as e:
                logger.error(f"[poller] Failed thought {entry_key}: {e}")
                with self._active_lock:
                    rc = self._active_conversations.get(cid, 1) - 1
                    if rc <= 0:
                        self._active_conversations.pop(cid, None)
                    else:
                        self._active_conversations[cid] = rc
                    self._active_thoughts.discard(entry_key)


    def _reschedule_active_tasks(self):
        """On poller startup, reschedule any active tasks that survived a restart."""
        from core.conversation_store import ConversationStore
        from core.poll_scheduler import PollScheduler
        store = ConversationStore.instance()
        scheduler = PollScheduler.instance()
        count = 0
        for conv in store.list_conversations():
            cid = conv["conversation_id"]
            _cache = store._load_cache(cid)
            if "agent_tasks" not in _cache.get("extra_keys", set()):
                continue
            all_tasks = store.get_extra(cid, "agent_tasks") or {}
            if not isinstance(all_tasks, dict):
                continue
            for task_id, task in all_tasks.items():
                if not isinstance(task, dict):
                    continue
                if task.get("status") not in ("active", "verifying"):
                    continue
                agent = task.get("agent", "")
                sched_key = f"{cid}::task::{task_id}"
                existing = scheduler.get(sched_key)
                if existing:
                    continue
                from core.tool_registry import AssignTaskHandler as _ATH_rs
                interval_s = _ATH_rs._get_task_delay(task)
                scheduler.schedule_delay(
                    cid, interval_s,
                    key=sched_key,
                    reason=f"[agent_task:{task_id}] resumed after restart ({agent})",
                    user_id=task.get("assigned_by", ""),
                )
                count += 1
                logger.info(f"[task] Rescheduled {task_id} for {agent} "
                            f"in conv {cid[:8]} (interval={interval_s}s)")
        if count:
            logger.info(f"[task] Rescheduled {count} active task(s) on startup")


    def _ensure_tasks_scheduled(self):
        """Watchdog: ensure every active task has a pending schedule.

        Called at each poll cycle. If a task is active but has no schedule
        (lost due to race condition, restart, etc.), recreate it.
        """
        from core.conversation_store import ConversationStore
        from core.poll_scheduler import PollScheduler
        sched = PollScheduler.instance()
        store = ConversationStore.instance()
        for conv in store.list_conversations():
            cid = conv["conversation_id"]
            _cache = store._load_cache(cid)
            if "agent_tasks" not in _cache.get("extra_keys", set()):
                continue
            all_tasks = _cache.get("extras", {}).get("agent_tasks") or {}
            if not isinstance(all_tasks, dict):
                continue
            for tid, task in all_tasks.items():
                if not isinstance(task, dict):
                    continue
                if task.get("status") not in ("active",):
                    continue
                sched_key = f"{cid}::task::{tid}"
                if sched.get(sched_key):
                    continue  # already scheduled
                # Don't reschedule if task is currently running
                with self._active_lock:
                    if sched_key in self._active_thoughts:
                        continue
                # Check limits before rescheduling
                _cancel = _check_task_limits(task, tid)
                if _cancel:
                    task["status"] = "cancelled"
                    task["cancel_reason"] = _cancel
                    all_tasks[tid] = task
                    store.set_extra(cid, "agent_tasks", all_tasks)
                    logger.info(f"[task-watchdog] Cancelled task {tid}: {_cancel}")
                    continue
                from core.tool_registry import AssignTaskHandler
                delay = AssignTaskHandler._get_task_delay(task)
                sched.schedule_delay(
                    cid, delay, key=sched_key,
                    reason=f"[agent_task:{tid}] watchdog reschedule ({task.get('agent', '?')})",
                    user_id=task.get("assigned_by", ""),
                )
                logger.info(f"[task-watchdog] Rescheduled lost task {tid} for "
                            f"{task.get('agent', '?')} in {cid[:8]}")


    def _ensure_thoughts_scheduled(self):
        """Watchdog: ensure every enabled autoconv thought has a pending schedule.

        Scans all conversations for random_thought::* extras with enabled=True.
        If no matching schedule exists in PollScheduler, creates one.
        This handles restarts where the PollScheduler file lost the schedule.
        """
        from core.conversation_store import ConversationStore
        from core.poll_scheduler import PollScheduler
        import random as _rng
        sched = PollScheduler.instance()
        store = ConversationStore.instance()
        for conv in store.list_conversations():
            cid = conv["conversation_id"]
            _cache = store._load_cache(cid)
            if not any(k.startswith("random_thought::") for k in _cache.get("extra_keys", set())):
                continue
            extra = _cache.get("extras", {})
            for key, val in extra.items():
                if not key.startswith("random_thought::") or not isinstance(val, dict):
                    continue
                if not val.get("enabled"):
                    continue
                agent = val.get("agent", key.split("::")[-1])
                agent_key = agent.lower()
                thought_key = f"{cid}::thought::{agent_key}"
                if sched.get(thought_key):
                    continue  # already scheduled
                # Not scheduled — recreate
                min_iv = val.get("min_interval", 10)
                max_iv = val.get("max_interval", 10)
                delay = _rng.randint(min_iv, max_iv)  # nosec B311
                sched.schedule_delay(
                    cid, delay, key=thought_key,
                    reason=f"[random_thought] watchdog reschedule ({agent})",
                    user_id=conv.get("user_id", ""),
                )
                logger.info(f"[thought-watchdog] Rescheduled autoconv for {agent} "
                            f"in {cid[:8]} (delay={delay}s)")
