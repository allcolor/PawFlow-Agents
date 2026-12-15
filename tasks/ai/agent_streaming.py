"""AgentLoopTask mixin — streaming agent execution.

Thread spawning, ACK return. The actual loop logic is in agent_core.py
(_run_agent_loop).
"""
import json
import logging
import os
import threading
import time
import uuid
from typing import List


# One-shot epoch taken when the module is first imported. Included in
# every /api/agent ack so the client can detect a server restart: the
# UI's SSE may believe it's still connected (half-open TCP) while the
# new process has no subscribers for its conversation. On mismatch the
# client force-reconnects SSE and picks up the buffered events.
SERVER_START_TIME = time.time()
_ACK_BG_START_DELAY_SECONDS = float(
    os.getenv("PAWFLOW_AGENT_ACK_BG_START_DELAY_MS", "10") or "10") / 1000.0

from core import FlowFile  # noqa: E402

logger = logging.getLogger(__name__)


def stamp_turn_identity(flowfile, user_msg_id: str) -> str:
    """Carry the submitting user message id into the turn as its turn id.

    The user message id IS the turn id: every assistant, thinking and tool row
    the turn produces persists and emits it, and the simplified chat view groups
    on it. Only the programmatic runtime API ever set `agent.request_msg_id`, so
    web chat turns ran with an empty one -- nothing downstream could stamp a
    `turn_id`, so the simplified view had no turn to build and silently rendered
    a classic transcript. A turn id the caller already chose always wins.
    """
    if not user_msg_id:
        return flowfile.get_attribute("agent.request_msg_id") or ""
    flowfile.set_attribute("_user_msg_id", user_msg_id)
    if not (flowfile.get_attribute("agent.request_msg_id") or ""):
        flowfile.set_attribute("agent.request_msg_id", user_msg_id)
    return flowfile.get_attribute("agent.request_msg_id") or ""


def can_preempt_running_turn(incoming_mode: dict, running_mode: dict) -> bool:
    """Whether an incoming trigger may reach a busy agent's running turn now.

    Agent triggers keep the sticky-mode rule: only the same mode, source and
    task preempt, anything else waits for the turn to end. A human message is
    never delayed. It preempts a user turn and a delegate_reply turn alike --
    queued behind a delegate turn it sat unread until the delegate finished,
    while typing the same text into the CLI terminal (grab) was read at once.
    The running turn keeps its delegate_reply ownership, so the delegator still
    gets its terminal reply; the end-of-turn drain then makes the next turn a
    user turn. An isolated external_request turn stays excluded: its context
    belongs to an external caller.
    """
    incoming_type = incoming_mode.get("type")
    running_type = running_mode.get("type")
    if incoming_type == "user" and running_type in {"user", "delegate_reply"}:
        return True
    return (incoming_type == running_type
            and incoming_mode.get("source_agent") == running_mode.get("source_agent")
            and incoming_mode.get("task_id") == running_mode.get("task_id"))


from tasks.ai.agent_sync import AgentSyncMixin  # noqa: E402
from tasks.ai.agent_side_channels import AgentSideChannelsMixin  # noqa: E402
from tasks.ai._agent_streaming_loop import _AgentStreamingLoopMixin  # noqa: E402


class AgentStreamingMixin(AgentSyncMixin, AgentSideChannelsMixin, _AgentStreamingLoopMixin):
    """Streaming agent execution + sync + side channels."""

    @staticmethod
    def _cancel_running_tools(conversation_id: str, agent_name: str) -> None:
        """Cancel every tool call the agent has in flight on its relays.

        A user message interrupts: the CLI's Escape stops the model's turn,
        but a relay command it launched (a long bash, a script) kept running
        until this was also called on the interrupt path.
        """
        try:
            from services.tool_relay_service import ToolRelayService
            ToolRelayService.cancel_agent(conversation_id, agent_name or "")
        except Exception:
            logger.warning("[agent:%s] tool relay cancel failed for %s",
                           conversation_id[:8], agent_name or "default",
                           exc_info=True)

    @staticmethod
    def _deliver_to_captured_tmux(conversation_id: str, agent_name: str,
                                  text: str, *, attachments: list = None,
                                  user_id: str = "",
                                  interrupt: bool = True) -> bool:
        """Type a user message into a tmux session working outside a worker.

        Reached only when a turn marker says the agent is busy while nothing
        preemptable is registered — the shape of a captured turn. The MITM
        proxy settles whether there is anywhere to deliver: its WebSocket is
        up exactly while a container lives, so a connected session is proof
        of a live tmux, independent of the turn bookkeeping that went stale.
        No connected session means no container to type into, and the message
        falls back to the queue.

        Attachments use the same scoped prompt materialization as a worker's
        live preempt. A captured turn has no registered provider client, but
        that must not downgrade a multimodal message to a text-only paste.
        ``interrupt=False`` (a /nimsg) submits without Escape and without
        cancelling the running tools, like a delegate.
        Returns True when the complete prompt reached the live container.
        """
        if not conversation_id or not ((text or "").strip() or attachments):
            return False
        if attachments and not user_id:
            return False
        try:
            from services.cc_interactive_event_service import (
                CCInteractiveEventService)
            live = CCInteractiveEventService.live_session(
                conversation_id, agent_name or "")
            if live is None:
                return False
            if getattr(live, "provider", "") == "codex-interactive":
                from core.codex_interactive_pool import CodexInteractivePool
                pool = CodexInteractivePool.instance()
            else:
                from core.claude_code_interactive_pool import (
                    InteractiveClaudeCodePool)
                pool = InteractiveClaudeCodePool.instance()
            state = pool.find_live_by_conv_agent(
                conversation_id, agent_name or "")
            if state is None:
                return False
            prompt = text
            if attachments:
                from core.llm_client import LLMClient
                provider = ("codex-interactive"
                            if getattr(live, "provider", "") == "codex-interactive"
                            else "claude-code-interactive")
                prompt = LLMClient(provider)._cci_preempt_prompt(
                    text, attachments, state, user_id, conversation_id,
                    agent_name)
            # This tmux is visibly running: a normal send waits behind that turn.
            # Escape + receipt-verified Enter is the live-preempt path.
            if interrupt:
                AgentStreamingMixin._cancel_running_tools(
                    conversation_id, agent_name)
                if not pool.send_interrupt(state, prompt):
                    return False
            elif not pool.send_queued(state, prompt):
                return False
        except Exception:
            logger.debug("captured-tmux delivery failed", exc_info=True)
            return False
        logger.info(
            "[agent:%s] preempted captured tmux turn agent=%s",
            conversation_id[:8], agent_name or "default")
        return True

    def _execute_streaming(self, flowfile: FlowFile) -> List[FlowFile]:
        """Streaming mode: returns ACK immediately, runs loop in background thread.

        _prepare_agent_context (which may compact) runs in the background
        thread, NOT here. This method returns in < 1s.
        """
        import time as _t_stream
        _stream_t0 = _t_stream.monotonic()
        def _stream_mark(label):
            _dt = (_t_stream.monotonic() - _stream_t0) * 1000
            if _dt > 200:
                logger.info("[stream-timing] %s: +%.0fms", label, _dt)

        def _stream_step(label, started, **extra):
            _step_ms = (_t_stream.monotonic() - started) * 1000
            _total_ms = (_t_stream.monotonic() - _stream_t0) * 1000
            if _step_ms > 50 or _total_ms > 200:
                _suffix = "".join(
                    f" {k}={v}" for k, v in extra.items()
                    if v is not None)
                logger.info(
                    "[stream-timing] %s step_ms=%.1f total_ms=%.1f%s",
                    label, _step_ms, _total_ms, _suffix)
        from core.conversation_event_bus import ConversationEventBus
        from core.conversation_store import ConversationStore
        _stream_mark("imports")

        # Parse body for conversation_id and user text (lightweight, no LLM)
        _original_content = flowfile.get_content()
        raw = _original_content.decode("utf-8", errors="replace")
        try:
            _body = json.loads(raw) if raw.strip().startswith("{") else {}
        except (json.JSONDecodeError, TypeError):
            _body = {}
        conversation_id = (
            _body.get("conversation_id")
            or flowfile.get_attribute("agent.conversation_id")
            or ""
        )
        _has_structured_ingress = (
            isinstance(_body, dict) and "ingress_messages" in _body)
        _ingress_body = (
            _body.get("ingress_messages") if _has_structured_ingress else [])
        if _has_structured_ingress and (
                not isinstance(_ingress_body, list) or not _ingress_body):
            flowfile.set_content(json.dumps({
                "error": "ingress_messages must be a non-empty array",
            }).encode("utf-8"))
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        _user_text = str(_body.get("message", "") or "")
        if _has_structured_ingress:
            _user_text = next((
                str(item.get("content") or "")
                for item in reversed(_ingress_body)
                if isinstance(item, dict) and item.get("role") == "user"
            ), "")
        _target = _body.get("target_agent", "") or _body.get("agent_name", "")
        _attachments_body = _body.get("attachments", []) if isinstance(_body, dict) else []
        _channel = flowfile.get_attribute("agent.client_channel") or "web"
        if (_has_structured_ingress or _user_text.strip()
                or _attachments_body) and not _target:
            flowfile.set_content(json.dumps({
                "error": "target_agent is required for user messages",
            }).encode("utf-8"))
            flowfile.set_attribute("http.response.status", "400")
            return [flowfile]
        _user_msg_id = _body.get("msg_id", "")
        # /nimsg: a user message submitted WITHOUT interrupting the agent. It
        # is delivered like a delegate: no Escape, no tool call cancelled.
        _no_interrupt = bool(_body.get("no_interrupt"))
        # Set ONLY by the programmatic runtime API (before stamping): those
        # transports retry on lost acks, so their ingress is idempotent and
        # acknowledged AFTER the durable write (B1-O: accepted = durably
        # persisted). Web chat keeps the asynchronous writer.
        _programmatic_turn_id = flowfile.get_attribute(
            "agent.request_msg_id") or ""
        stamp_turn_identity(flowfile, _user_msg_id)

        # Authorization has to happen HERE, not in _prepare_agent_context.
        # This method pre-persists the user message and publishes it to every
        # SSE subscriber, then hands the turn to a background thread -- so a
        # check that lives downstream of the thread boundary runs after the
        # write it was meant to prevent, and raises where no HTTP response is
        # left to turn into a 404. The preempt logic just below is a reason of
        # its own: it cancels whatever agent is running on this conversation.
        if conversation_id:
            from core.conversation_access import (
                ConversationAccessError, authorize_message_submission,
            )
            try:
                authorize_message_submission(
                    conversation_id,
                    flowfile.get_attribute("http.auth.principal") or "")
            except ConversationAccessError:
                flowfile.set_content(json.dumps({
                    "error": "Conversation not found",
                }).encode())
                flowfile.set_attribute("http.response.status", "404")
                return [flowfile]

        bus = ConversationEventBus.instance()

        def _ack_message_count() -> int:
            try:
                return int(ConversationStore.instance().get_extra_snapshot(
                    conversation_id, "_meta_msg_count", 0) or 0)
            except Exception:
                return 0

        def _duplicate_programmatic_ack():
            # A late retry may arrive AFTER the original turn finished: replay
            # the durable terminal instead of waiting for a past done event.
            final = {}
            try:
                # A retried turn's terminal is recent: bounded tail only.
                rows = (ConversationStore.instance().load_page(
                    conversation_id, limit=500, user_id=_uid) or {}
                ).get("messages") or []
                for row in reversed(rows):
                    if (str(row.get("turn_id") or "")
                            == _programmatic_turn_id
                            and row.get("turn_final")):
                        final = {
                            "response": str(row.get("content") or ""),
                            "final_msg_id": str(row.get("msg_id") or ""),
                            "agent_name": str(
                                row.get("agent") or _target or ""),
                        }
                        break
            except Exception:
                logger.debug(
                    "terminal replay lookup failed", exc_info=True)
            payload = {
                "status": "accepted",
                "duplicate": True,
                "conversation_id": conversation_id,
                "message_count": _ack_message_count(),
                "server_start_time": SERVER_START_TIME,
                "run_handle": flowfile.get_attribute(
                    "agent.run_handle") or "",
                "wait_for_done": not bool(final),
            }
            payload.update(final)
            flowfile.set_content(json.dumps(payload).encode("utf-8"))
            flowfile.set_attribute("agent.conversation_id", conversation_id)
            return [flowfile]

        _stream_mark("body_parsed")

        # If agent thread already running FOR THIS AGENT, preempt or queue
        _agent_key = f"{conversation_id}:{_target}" if _target else conversation_id
        _thread_name = f"agent-stream-{_agent_key}"
        _thread_active = any(
            t.is_alive() and t.name == _thread_name
            for t in threading.enumerate())
        with self._active_contexts_lock:
            _active_turn_marker = self._active_turns.get(_agent_key)
            _active_context_marker = self._active_contexts.get(_agent_key)
            _active_client_marker = self._active_claude_client.get(_agent_key)
        _already_active = bool(
            _active_turn_marker
            or _active_context_marker
            or _active_client_marker
            or _thread_active)
        if _already_active:
            _marker_generation = None
            if isinstance(_active_turn_marker, dict):
                _marker_generation = _active_turn_marker.get("generation")
            with self._conv_gen_lock:
                _current_generation = self._conv_generation.get(_agent_key, 0)
            _stale_generation = (
                _marker_generation is not None
                and _marker_generation != _current_generation)
            _thread_only = (
                _thread_active
                and not _active_turn_marker
                and not _active_context_marker
                and not _active_client_marker)
            if _stale_generation or _thread_only:
                logger.info(
                    "[agent:%s] ignoring stale stopped turn before new user message "
                    "(thread=%s marker_gen=%s current_gen=%s)",
                    conversation_id[:8], _thread_active,
                    _marker_generation, _current_generation)
                with self._active_contexts_lock:
                    self._active_turns.pop(_agent_key, None)
                    self._active_contexts.pop(_agent_key, None)
                    self._active_claude_client.pop(_agent_key, None)
                _already_active = False
        _stream_mark("active_check")
        # A live agent can temporarily have no _active_contexts entry: context
        # preparation, provider compact/restart, and final cleanup all run
        # outside _run_agent_loop's push/pop window. Treat either the thread or
        # the provider-agnostic _active_turns marker as authoritative here;
        # missing that marker lets a retry start a duplicate provider turn.
        if _already_active:
            with self._active_contexts_lock:
                if _agent_key not in self._active_contexts:
                    logger.info(
                        "[agent:%s] active turn has no context yet — treating as busy",
                        conversation_id[:8])

        # Source of truth: persist the user message to the transcript
        # IMMEDIATELY, before any routing decision (fresh turn, preempt
        # via stdin, or PendingQueue). This MUST run on every path —
        # otherwise a fresh-turn user message exists only in CC's
        # in-memory session and is lost from PawFlow's on-disk state
        # (transcript/shared/agent ctx) the moment CC compacts or dies.
        from core.conversation_writer import ConversationWriter
        from core._conversation_store_append import MessageIdempotencyConflict
        from core.llm_client import stamp_message
        _uid = flowfile.get_attribute("http.auth.principal") or ""
        _stamped_user = None
        _runtime = None
        # /msg @all: the one ALL row is already persisted and fanned out to
        # every agent context (_user_message_delivery); this ingress only
        # delivers it to _target.
        _broadcast_persisted = bool(
            flowfile.get_attribute("broadcast_pre_persisted"))
        _skip_pre_persist = (bool(flowfile.get_attribute("skip_pre_persist"))
                             or _broadcast_persisted)
        _persisted_source = {"type": "user", "name": _uid,
                             "target_agent": ("ALL" if _broadcast_persisted
                                              else _target or None)}
        try:
            _source_raw = flowfile.get_attribute("message_source") or ""
            _source_value = (json.loads(_source_raw)
                             if isinstance(_source_raw, str) and _source_raw
                             else _source_raw)
            if (isinstance(_source_value, dict)
                    and _source_value.get("type") in {
                        "a2a", "agent_delegate",
                        "cross_conversation_delegate"}):
                _persisted_source = dict(_source_value)
                # Transport provenance is internal, but routing identity remains
                # authoritative at the authenticated AgentRequest boundary.
                _persisted_source["target_agent"] = _target or None
        except Exception:
            logger.debug("invalid internal message_source ignored", exc_info=True)
        def _stamp_authority(msg, content=None):
            """Record the user-mandate lineage (policy gating) on the stamped row.

            A message addressed to an agent whose turn is active revises that
            agent's lineage; otherwise a new lineage starts. Never breaks ingress.
            """
            try:
                from core.authorization_context import record_user_ingress
                _ref = record_user_ingress(
                    user_id=_uid, conversation_id=conversation_id,
                    agent_name=_target or "",
                    message_id=str(msg.get("msg_id") or ""),
                    turn_id=str(msg.get("msg_id") or ""),
                    content=(_user_text if content is None else content),
                    steering=bool(_already_active))
                if _ref is not None:
                    msg.setdefault("source", {})["authorization"] = _ref.to_dict()
            except Exception:
                logger.debug("authorization ingress record failed", exc_info=True)

        def _apply_pre_user_hook(msg, attachments):
            from core.agent_hooks import AgentHookRunner
            hook_started = _t_stream.monotonic()
            result = AgentHookRunner(
                user_id=_uid,
                conversation_id=conversation_id,
                agent_name=_target or "",
            ).run("pre_user_message", {
                "message": dict(msg),
                "content": msg.get("content", ""),
                "attachments": attachments,
                "target_agent": _target or "",
                "channel": _channel,
            }, fail_policy="closed")
            _stream_step(
                "pre_user_hook", hook_started,
                decision=result.get("decision"))
            if result.get("decision") == "block":
                raise PermissionError(
                    result.get("reason") or "blocked by hook")
            if result.get("decision") == "replace":
                payload = result.get("payload") or {}
                replacement = payload.get("message")
                if isinstance(replacement, dict):
                    msg.update(replacement)
                elif "content" in payload:
                    msg["content"] = payload.get("content")

        if _has_structured_ingress:
            try:
                _stamped_ingress = []
                for _ingress_raw in _ingress_body:
                    if not isinstance(_ingress_raw, dict):
                        raise ValueError(
                            "Each ingress message must be an object")
                    _ingress_role = str(
                        _ingress_raw.get("role") or "")
                    if _ingress_role not in {"user", "tool"}:
                        raise ValueError(
                            "Structured ingress role must be user or tool")
                    _ingress_msg = dict(_ingress_raw)
                    _ingress_attachments = (
                        _ingress_msg.get("attachments") or [])
                    if (_ingress_role == "user"
                            and not _ingress_msg.get("content")
                            and not _ingress_attachments):
                        raise ValueError(
                            "User ingress requires content or attachments")
                    if (_ingress_role == "tool"
                            and not str(_ingress_msg.get(
                                "tool_call_id") or "").strip()):
                        raise ValueError(
                            "Tool ingress requires tool_call_id")
                    _ingress_source = _ingress_msg.get("source")
                    if not isinstance(_ingress_source, dict):
                        _ingress_source = {}
                    else:
                        _ingress_source = dict(_ingress_source)
                    _ingress_source.setdefault(
                        "type", "user" if _ingress_role == "user"
                        else "api_client_tool_result")
                    if _ingress_role == "user":
                        _ingress_source.setdefault("name", _uid)
                    _ingress_source["target_agent"] = _target or None
                    _ingress_msg["source"] = _ingress_source
                    _ingress_msg["channel"] = _channel
                    _ingress_msg = stamp_message(
                        _ingress_msg, conversation_id)
                    if _ingress_role == "user":
                        _stamp_authority(
                            _ingress_msg,
                            content=_ingress_msg.get("content", ""))
                        _apply_pre_user_hook(
                            _ingress_msg, _ingress_attachments)
                    _stamped_ingress.append(_ingress_msg)
                flowfile.set_attribute(
                    "pre_user_message_hook_applied", "1")

                from core.agent_runtime_router import (
                    AgentRuntimeRouter,
                    AgentRuntimeRoutingError,
                )
                try:
                    _runtime = AgentRuntimeRouter.instance().resolve(
                        conversation_id, _target)
                except AgentRuntimeRoutingError as _routing_error:
                    flowfile.set_content(json.dumps({
                        "error": str(_routing_error),
                        "code": _routing_error.code,
                        "conversation_id": conversation_id,
                    }).encode("utf-8"))
                    flowfile.set_attribute("http.response.status", "503")
                    flowfile.set_attribute(
                        "agent.conversation_id", conversation_id)
                    return [flowfile]

                _cw = ConversationWriter.for_conversation(conversation_id)
                _batch_items = []
                for _ingress_msg in _stamped_ingress:
                    _event_data = {
                        "role": _ingress_msg.get("role", ""),
                        "content": _ingress_msg.get("content", ""),
                        "msg_id": _ingress_msg.get("msg_id", ""),
                        "ts": _ingress_msg.get("ts"),
                        "source": _ingress_msg.get("source") or {},
                        "channel": _channel,
                        "attachments": _ingress_msg.get("attachments") or [],
                    }
                    if _ingress_msg.get("tool_call_id"):
                        _event_data["tool_call_id"] = (
                            _ingress_msg["tool_call_id"])
                    _batch_items.append({
                        "msg": dict(_ingress_msg),
                        "agent_name": _target or "",
                        "user_id": _uid,
                        "sse_events": [{
                            "type": "new_message",
                            "data": _event_data,
                        }],
                    })
                try:
                    _inserted = _cw.enqueue_messages_if_absent(
                        _batch_items)
                except MessageIdempotencyConflict as _ic:
                    flowfile.set_content(json.dumps({
                        "error": str(_ic),
                        "code": "idempotency_conflict",
                        "conversation_id": conversation_id,
                    }).encode("utf-8"))
                    flowfile.set_attribute("http.response.status", "409")
                    flowfile.set_attribute(
                        "agent.conversation_id", conversation_id)
                    return [flowfile]
                if not _inserted:
                    return _duplicate_programmatic_ack()
                _stamped_user = next((
                    msg for msg in reversed(_stamped_ingress)
                    if msg.get("role") == "user"
                ), _stamped_ingress[-1])
                _stream_mark("pre_persist_enqueue")
            except PermissionError as _hook_err:
                flowfile.set_content(json.dumps({
                    "error": str(_hook_err),
                }).encode("utf-8"))
                flowfile.set_attribute("http.response.status", "403")
                return [flowfile]
            except Exception as _pe:
                logger.exception(
                    "[agent:%s] structured ingress persistence failed",
                    conversation_id[:8])
                flowfile.set_content(json.dumps({
                    "error": str(_pe),
                    "code": "ingress_persistence_failed",
                    "conversation_id": conversation_id,
                }).encode("utf-8"))
                flowfile.set_attribute("http.response.status", "503")
                flowfile.set_attribute(
                    "agent.conversation_id", conversation_id)
                return [flowfile]

        if (not _has_structured_ingress
                and (_user_text.strip() or _attachments_body)):
            _stamped_user = stamp_message({
                "role": "user",
                "content": _user_text,
                "source": dict(_persisted_source),
                "msg_id": _user_msg_id or None,
                "channel": _channel,
            }, conversation_id)
            _stream_mark("stamped")
            _stamp_authority(_stamped_user)
            if _attachments_body:
                _stamped_user["attachments"] = _attachments_body
            try:
                from core.agent_hooks import AgentHookRunner
                _hook_started = _t_stream.monotonic()
                _pre_user = AgentHookRunner(
                    user_id=_uid,
                    conversation_id=conversation_id,
                    agent_name=_target or "",
                ).run("pre_user_message", {
                    "message": dict(_stamped_user),
                    "content": _stamped_user.get("content", ""),
                    "attachments": _attachments_body,
                    "target_agent": _target or "",
                    "channel": _channel,
                }, fail_policy="closed")
                _stream_step(
                    "pre_user_hook",
                    _hook_started,
                    decision=_pre_user.get("decision"))
                if _pre_user.get("decision") == "block":
                    reason = _pre_user.get("reason") or "blocked by hook"
                    flowfile.set_content(json.dumps({"error": reason}).encode())
                    flowfile.set_attribute("http.response.status", "403")
                    return [flowfile]
                if _pre_user.get("decision") == "replace":
                    _payload = _pre_user.get("payload") or {}
                    _msg = _payload.get("message")
                    if isinstance(_msg, dict):
                        _stamped_user.update(_msg)
                    elif "content" in _payload:
                        _stamped_user["content"] = _payload.get("content")
                    if isinstance(_stamped_user.get("content"), str):
                        _user_text = _stamped_user.get("content") or ""
                        if isinstance(_body, dict):
                            _body["message"] = _user_text
                            flowfile.set_content(json.dumps(_body).encode("utf-8"))
                flowfile.set_attribute("pre_user_message_hook_applied", "1")
            except Exception as _hook_err:
                flowfile.set_content(json.dumps({
                    "error": f"pre_user_message hook failed: {_hook_err}",
                }).encode())
                flowfile.set_attribute("http.response.status", "403")
                return [flowfile]
            from core.agent_runtime_router import (
                AgentRuntimeRouter,
                AgentRuntimeRoutingError,
            )
            try:
                _runtime = AgentRuntimeRouter.instance().resolve(
                    conversation_id, _target)
            except AgentRuntimeRoutingError as _routing_error:
                flowfile.set_content(json.dumps({
                    "error": str(_routing_error),
                    "code": _routing_error.code,
                    "conversation_id": conversation_id,
                }).encode("utf-8"))
                flowfile.set_attribute("http.response.status", "503")
                flowfile.set_attribute(
                    "agent.conversation_id", conversation_id)
                return [flowfile]
            _is_workflow = (
                _runtime is not None and _runtime.runtime_kind == "workflow")
            if _is_workflow:
                try:
                    from core.agent_inbox_store import AgentInboxStore
                    _inbox = AgentInboxStore.instance()
                    _canonical_agent = _runtime.canonical_agent_name
                    _receipt_source = str(
                        (_stamped_user.get("source") or {}).get("type")
                        or _channel or "user")
                    _inbox.prepare_receipt(
                        conversation_id, _canonical_agent,
                        dict(_stamped_user), _receipt_source)
                    # Shared delegates may already have persisted this exact
                    # row. The idempotent writer call is still required so
                    # Workflow ingress has one uniform transcript boundary.
                    _cw = ConversationWriter.for_conversation(conversation_id)
                    _cw.enqueue_message_if_absent(
                        dict(_stamped_user),
                        agent_name=_canonical_agent,
                        user_id=_uid,
                        sse_events=[{"type": "new_message", "data": {
                            "role": "user",
                            "content": _stamped_user.get("content", ""),
                            "msg_id": _stamped_user.get("msg_id", ""),
                            "ts": _stamped_user.get("ts"),
                            "source": _stamped_user.get("source") or {},
                            "channel": _channel,
                            "attachments": _attachments_body,
                        }}])
                    _inbox.mark_transcript_persisted(
                        conversation_id, _canonical_agent,
                        str(_stamped_user.get("msg_id") or ""))
                except Exception as _pe:
                    logger.exception("workflow ingress persistence failed")
                    flowfile.set_content(json.dumps({
                        "error": str(_pe),
                        "code": "workflow_ingress_persistence_failed",
                        "conversation_id": conversation_id,
                    }).encode("utf-8"))
                    flowfile.set_attribute("http.response.status", "503")
                    flowfile.set_attribute(
                        "agent.conversation_id", conversation_id)
                    return [flowfile]
            elif not _skip_pre_persist:
                try:
                    _writer_started = _t_stream.monotonic()
                    _cw = ConversationWriter.for_conversation(conversation_id)
                    _stream_step("writer_obtained", _writer_started)
                    _enqueue_started = _t_stream.monotonic()
                    _ingress_sse = [{"type": "new_message", "data": {
                        "role": "user",
                        "content": _stamped_user.get("content", ""),
                        "msg_id": _stamped_user.get("msg_id", ""),
                        "ts": _stamped_user.get("ts"),
                        "source": _stamped_user.get("source") or {},
                        "channel": _channel,
                        "attachments": _attachments_body,
                    }}]
                    if _programmatic_turn_id:
                        # Idempotent ingress: the duplicate check and the
                        # append share one durable boundary. A retried
                        # turn_id NEVER starts a second turn — the retry is
                        # acknowledged as the already-accepted original.
                        from core._conversation_store_append import (
                            MessageIdempotencyConflict)
                        try:
                            _inserted = _cw.enqueue_message_if_absent(
                                dict(_stamped_user),
                                agent_name=_target or "",
                                user_id=_uid, sse_events=_ingress_sse)
                        except MessageIdempotencyConflict as _ic:
                            # Same idempotency key, DIFFERENT payload:
                            # explicit 409, never a silent dedupe.
                            flowfile.set_content(json.dumps({
                                "error": str(_ic),
                                "code": "idempotency_conflict",
                                "conversation_id": conversation_id,
                            }).encode("utf-8"))
                            flowfile.set_attribute(
                                "http.response.status", "409")
                            flowfile.set_attribute(
                                "agent.conversation_id", conversation_id)
                            return [flowfile]
                        if not _inserted:
                            # A late retry may arrive AFTER the original
                            # turn finished: replay the durable terminal
                            # instead of pointing the caller at a `done`
                            # event that already passed.
                            _final = {}
                            try:
                                # Bounded tail: the terminal is recent.
                                _rows = (ConversationStore.instance().load_page(
                                    conversation_id, limit=500,
                                    user_id=_uid) or {}
                                ).get("messages") or []
                                for _row in reversed(_rows):
                                    if str(_row.get("turn_id") or "") \
                                            == _programmatic_turn_id \
                                            and _row.get("turn_final"):
                                        _final = {
                                            "response": str(
                                                _row.get("content") or ""),
                                            "final_msg_id": str(
                                                _row.get("msg_id") or ""),
                                            "agent_name": str(
                                                _row.get("agent")
                                                or _target or ""),
                                        }
                                        break
                            except Exception:
                                logger.debug(
                                    "terminal replay lookup failed",
                                    exc_info=True)
                            _ack_payload = {
                                "status": "accepted",
                                "duplicate": True,
                                "conversation_id": conversation_id,
                                "message_count": _ack_message_count(),
                                "server_start_time": SERVER_START_TIME,
                                "run_handle": flowfile.get_attribute(
                                    "agent.run_handle") or "",
                                "wait_for_done": not bool(_final)}
                            _ack_payload.update(_final)
                            flowfile.set_content(
                                json.dumps(_ack_payload).encode("utf-8"))
                            flowfile.set_attribute(
                                "agent.conversation_id", conversation_id)
                            return [flowfile]
                    else:
                        _cw.enqueue_message(
                            dict(_stamped_user), agent_name=_target or "",
                            user_id=_uid,
                            wait=(_channel == "telegram"),
                            sse_events=_ingress_sse)
                    _stream_step("pre_persist_enqueue", _enqueue_started)
                except Exception as _pe:
                    if _programmatic_turn_id:
                        # Ack-after-persist: a failed durable write must be
                        # a refused submission, never an accepted turn whose
                        # user message is missing from the transcript.
                        logger.exception(
                            "[agent:%s] idempotent ingress persistence "
                            "failed", conversation_id[:8])
                        flowfile.set_content(json.dumps({
                            "error": str(_pe),
                            "code": "ingress_persistence_failed",
                            "conversation_id": conversation_id,
                        }).encode("utf-8"))
                        flowfile.set_attribute(
                            "http.response.status", "503")
                        flowfile.set_attribute(
                            "agent.conversation_id", conversation_id)
                        return [flowfile]
                    logger.warning(
                        "[agent:%s] pre-persist user message failed: %s",
                        conversation_id[:8], _pe)

        def _ensure_stamped_user():
            nonlocal _stamped_user
            if _stamped_user is None and (_user_text.strip() or _attachments_body):
                _stamped_user = stamp_message({
                    "role": "user",
                    "content": _user_text,
                    "source": dict(_persisted_source),
                    "msg_id": _user_msg_id or None,
                    "channel": _channel,
                }, conversation_id)
                if _attachments_body:
                    _stamped_user["attachments"] = _attachments_body
                _stamp_authority(_stamped_user)
            return _stamped_user

        def _queue_pending_user(source: str, publish: bool = True) -> bool:
            msg = _ensure_stamped_user()
            if not msg:
                return False
            _enqueue_dict = dict(msg)
            if not _skip_pre_persist or _broadcast_persisted:
                # The message was already persisted (and added to the agent
                # context) by the pre-persist above. The next drain must NOT
                # append it a second time or the transcript/context gets a
                # duplicate user row (seen as the same image described twice).
                _enqueue_dict["_already_persisted"] = True
            from core.pending_queue import PendingQueue
            queued = PendingQueue.for_agent(
                conversation_id, _target or "").enqueue(
                    _enqueue_dict, source=source)
            if not queued:
                logger.info(
                    "[agent:%s] pending message rejected after force stop "
                    "(source=%s msg_id=%s)",
                    conversation_id[:8], source,
                    _enqueue_dict.get("msg_id", ""))
                return False
            if publish:
                bus.publish_event(conversation_id, "message_queued", {
                    "conversation_id": conversation_id})
            return True

        # Workflow ingress always reaches its queue-only adapter, including
        # messages submitted while a run is active. The canonical row is already
        # enqueued above, so the coordinator owns only execution/finalization.
        if _stamped_user is not None and _runtime is not None:
            if _runtime.runtime_kind == "workflow":
                try:
                    from core.workflow_agent_runtime import prepare_workflow_turn
                    _prepared = prepare_workflow_turn(
                        conversation_id=conversation_id,
                        agent_name=_runtime.canonical_agent_name,
                        user_id=_uid,
                        message=_user_text,
                        attachments=_attachments_body,
                        message_id=str(_stamped_user.get("msg_id") or ""),
                        channel=_channel,
                        permission_mode=(
                            flowfile.get_attribute("agent.permission_mode")
                            or "default"),
                        source=dict(_stamped_user.get("source") or {}),
                    )
                    _workflow_ack = _runtime.adapter.submit(_prepared)
                except Exception as _workflow_error:
                    logger.exception("workflow turn submission failed")
                    flowfile.set_content(json.dumps({
                        "error": str(_workflow_error),
                        "code": "workflow_submission_failed",
                        "conversation_id": conversation_id,
                    }).encode("utf-8"))
                    flowfile.set_attribute("http.response.status", "503")
                    flowfile.set_attribute(
                        "agent.conversation_id", conversation_id)
                    return [flowfile]
                flowfile.set_content(json.dumps({
                    "status": "accepted",
                    "conversation_id": conversation_id,
                    "message_count": _ack_message_count(),
                    "server_start_time": SERVER_START_TIME,
                    "wait_for_done": True,
                    "runtime_kind": "workflow",
                    "run_id": _workflow_ack.get("run_id") or "",
                    "queued": bool(_workflow_ack.get("queued")),
                }).encode("utf-8"))
                flowfile.set_attribute("agent.conversation_id", conversation_id)
                flowfile.set_attribute("agent.streaming", "true")
                return [flowfile]

        # A published external agent owns its local TUI. Route only idle turns;
        # LLM preemption remains on the characterized path below.
        if _stamped_user is not None and not _already_active:
            from services.external_agent_runtime_router import (
                route_external_agent_prompt)
            _external_kind, _external_routed = route_external_agent_prompt(
                conversation_id, _target, _user_text,
                str(_stamped_user.get("msg_id") or ""),
                channel=_channel, attachments=_attachments_body)
            if _external_routed is True:
                logger.info(
                    "[agent:%s] routed webchat prompt to %s runtime "
                    "agent=%s msg_id=%s", conversation_id[:8], _external_kind,
                    _target, _stamped_user.get("msg_id", ""))
                ack = json.dumps({
                    "status": "accepted",
                    "conversation_id": conversation_id,
                    "message_count": _ack_message_count(),
                    "server_start_time": SERVER_START_TIME,
                    # AgentRuntimeAPI/A2A callers may now correlate the eventual
                    # send_agent_message response with this request msg_id.
                    "wait_for_done": True,
                    "external_terminal": _external_kind == "external_mcp",
                    "external_runtime": _external_kind,
                })
                flowfile.set_content(ack.encode("utf-8"))
                flowfile.set_attribute("agent.conversation_id", conversation_id)
                flowfile.set_attribute("agent.streaming", "true")
                return [flowfile]
            if _external_routed is False:
                from services.mcp_terminal_router import (
                    complete_published_terminal_target)
                complete_published_terminal_target(
                    conversation_id, _target,
                    str(_stamped_user.get("msg_id") or ""), "",
                    error=("Published MCP terminal is unavailable"
                           if _external_kind == "external_mcp"
                           else "External AG-UI agent is unavailable"))
                flowfile.set_content(json.dumps({
                    "error": ("Published MCP terminal is unavailable"
                              if _external_kind == "external_mcp"
                              else "External AG-UI agent is unavailable"),
                    "code": _external_kind + "_unavailable",
                    "conversation_id": conversation_id,
                }).encode("utf-8"))
                flowfile.set_attribute("http.response.status", "503")
                flowfile.set_attribute("agent.conversation_id", conversation_id)
                return [flowfile]

        _fast_restart_after_preempt = False
        if _already_active:
            # Sticky-mode rule: an agent trigger only preempts a running
            # turn of its own mode + source; a mismatch is queued so the
            # turn finishes with a coherent reply tag. A human message is
            # never delayed: it also preempts a delegate_reply turn (see
            # can_preempt_running_turn).
            _incoming_mode = {"type": "user", "source_agent": None}
            try:
                _raw_ms = flowfile.get_attribute("message_source") or ""
                if _raw_ms:
                    _ms = json.loads(_raw_ms) if isinstance(_raw_ms, str) else _raw_ms
                    if isinstance(_ms, dict) and _ms.get("type") == "agent_delegate":
                        _incoming_mode = {
                            "type": "delegate_reply",
                            "source_agent": _ms.get("from", ""),
                            "task_id": _ms.get("task_id", ""),
                        }
                    elif (isinstance(_ms, dict)
                          and _ms.get("type") in {
                              "a2a", "cross_conversation_delegate"}):
                        _incoming_mode = {
                            "type": "external_request",
                            "source_agent": _ms.get("task_id", ""),
                        }
            except Exception:
                logger.debug("exception suppressed", exc_info=True)
            with self._active_contexts_lock:
                _active_client = self._active_claude_client.get(_agent_key)
                _active_ctx = self._active_contexts.get(_agent_key) or {}
                _active_turn = self._active_turns.get(_agent_key) or {}
            _running_mode = _active_ctx.get("_turn_mode") or {
                "type": "user", "source_agent": None}
            _modes_match = can_preempt_running_turn(_incoming_mode, _running_mode)
            if not _modes_match:
                logger.info(
                    "[agent:%s] mode mismatch (incoming=%s/%s, running=%s/%s) "
                    "→ queuing for next turn",
                    conversation_id[:8],
                    _incoming_mode.get("type"),
                    _incoming_mode.get("source_agent") or "-",
                    _running_mode.get("type"),
                    _running_mode.get("source_agent") or "-")

            _live_cli = bool(
                _active_client
                and getattr(_active_client, 'supports_live_preempt', False)
                and hasattr(_active_client, 'send_user_message'))
            # Submitted now WITHOUT interrupting: a /nimsg, or an agent trigger
            # of another mode. Queued, it waited for the whole CLI turn (a CLI
            # turn is one PawFlow iteration, nothing drains it before the end).
            # An external_request turn stays closed: its context belongs to an
            # external caller.
            _submit_quietly = (
                _live_cli and _user_text and not _body.get("attachments")
                and _running_mode.get("type") != "external_request"
                and (_no_interrupt or not _modes_match))
            if _submit_quietly:
                _quiet = _ensure_stamped_user() or {}
                if _active_client.send_queued_message(
                        _user_text, user_id=_uid,
                        conversation_id=conversation_id, agent_name=_target,
                        msg_id=str(_quiet.get("msg_id") or "")):
                    # The CLI now holds this user message, exactly as after
                    # send_user_message: mark the turn as preempted so the
                    # final drain retires the rescue copy instead of replaying
                    # it as a new turn. send_queued_message itself leaves the
                    # flag alone because it also pastes inbox notices, which
                    # have no rescue copy (incident 2026-11-16: four quiet
                    # submissions delivered mid-turn, then again as a turn).
                    _active_client._had_preempts_this_turn = True
                    _queue_pending_user(source="preempt_rescue", publish=False)
                    logger.info(
                        "[agent:%s] submitted to the running %s without "
                        "interrupting it", conversation_id[:8],
                        _target or "default")
                    flowfile.set_content(json.dumps({
                        "status": "accepted", "conversation_id": conversation_id,
                        "message_count": _ack_message_count(),
                        "server_start_time": SERVER_START_TIME,
                        "wait_for_done": False}).encode("utf-8"))
                    flowfile.set_attribute("agent.conversation_id", conversation_id)
                    return [flowfile]
                logger.warning(
                    "[agent:%s] %s did not accept the message; queuing it",
                    conversation_id[:8], _target or "default")
            elif _live_cli and _user_text and _modes_match:
                # A user message interrupts: every tool call the agent has in
                # flight is cancelled before the message goes in.
                self._cancel_running_tools(conversation_id, _target)
                _attachments = _body.get("attachments", [])
                if _active_client.send_user_message(
                    _user_text,
                    attachments=_attachments,
                    user_id=_uid,
                    conversation_id=conversation_id,
                    agent_name=_target,
                ):
                    _rescued = _queue_pending_user(source="preempt_rescue", publish=False)
                    logger.info(
                        "[agent:%s] preempted active provider session%s",
                        conversation_id[:8],
                        "; queued rescue" if _rescued else "")
                    ack = json.dumps({"status": "accepted", "conversation_id": conversation_id,
                                      "message_count": _ack_message_count(),
                                      "server_start_time": SERVER_START_TIME,
                                      "wait_for_done": False})
                    flowfile.set_content(ack.encode("utf-8"))
                    flowfile.set_attribute("agent.conversation_id", conversation_id)
                    return [flowfile]
                else:
                    # send_user_message returned False. For Codex/Gemini this
                    # can mean the provider killed the one-shot CLI and needs
                    # an immediate resume turn. For non-kill cases we keep the
                    # existing queue-and-wait behavior.
                    _preempt_killed = bool(
                        getattr(_active_client, "_preempt_killed", False)
                        or getattr(_active_client, "_fast_restart_after_preempt", False)
                    )
                    if _preempt_killed:
                        _fast_restart_after_preempt = True
                        with self._conv_gen_lock:
                            self._conv_generation[_agent_key] = (
                                self._conv_generation.get(_agent_key, 0) + 1)
                        logger.info(
                            "[agent:%s] preempt killed provider CLI — fast-restarting %s",
                            conversation_id[:8], _target or "default")
                    if _preempt_killed:
                        _already_active = False
                        with self._active_contexts_lock:
                            self._active_claude_client.pop(_agent_key, None)
                            self._active_contexts.pop(_agent_key, None)
                    else:
                        logger.warning(
                            "[agent:%s] live preempt was not acknowledged; "
                            "keeping active turn and queuing message",
                            conversation_id[:8])

            # API providers (openai, openai-responses, anthropic, ...) have no
            # stdin/tmux to interrupt, so a new user message cannot be typed
            # into the running session. The only way to make it count NOW is to
            # abort the in-flight HTTP stream (closing the connection), cancel
            # in-flight tool calls, bump the generation so the running worker
            # stops cleanly, and let the fall-through below seed a fresh turn
            # with this same message -- the fast-restart semantics the CLI
            # preempt uses when the provider kills its one-shot session.
            if (_active_client
                    and not getattr(_active_client, 'supports_live_preempt', False)
                    and hasattr(_active_client, 'abort')
                    and _user_text and _modes_match and not _no_interrupt):
                # Soft preempt (API) : si le worker est entre iterations
                # (tool call en cours, ou idle) il n'y a AUCUNE connexion HTTP
                # active (_active_http_conn est None). Tuer le thread puis
                # recharger tout le contexte depuis le disque est un gaspillage
                # pur — le contexte est une liste Python en memoire. On cancel
                # les tool calls in-flight (ils repondent "cancelled"), on
                # queue le message, et le worker VIVANT le draine au debut de
                # la prochaine iteration (_alc_iteration_body appelle
                # drain_pending avant chaque appel LLM) : le LLM lit
                # naturellement le message, sans reload ni perte de contexte.
                _in_flight_stream = bool(
                    getattr(_active_client, "_active_http_conn", None))
                if not _in_flight_stream:
                    logger.info(
                        "[agent:%s] preempting active API provider session"
                        " (soft — cancel toolcalls + queue, no reload) agent=%s",
                        conversation_id[:8], _target or "default")
                    try:
                        from services.tool_relay_service import ToolRelayService
                        ToolRelayService.cancel_agent(
                            conversation_id, _target or "")
                    except Exception as _tc:
                        logger.debug(
                            "[agent:%s] tool relay cancel failed: %s",
                            conversation_id[:8], _tc)
                    _queue_pending_user(source="preempt_soft", publish=True)
                    _ack_soft = json.dumps({
                        "status": "accepted",
                        "conversation_id": conversation_id,
                        "message_count": _ack_message_count(),
                        "server_start_time": SERVER_START_TIME,
                        "wait_for_done": False,
                    })
                    flowfile.set_content(_ack_soft.encode("utf-8"))
                    flowfile.set_attribute("agent.conversation_id", conversation_id)
                    return [flowfile]
                # Un stream LLM est en cours : on doit l'interrompre.
                logger.info(
                    "[agent:%s] preempting active API provider session"
                    " (abort + fast-restart) agent=%s",
                    conversation_id[:8], _target or "default")
                try:
                    _active_client.abort()
                except Exception as _ab:
                    logger.debug(
                        "[agent:%s] API abort failed: %s",
                        conversation_id[:8], _ab)
                try:
                    from services.tool_relay_service import ToolRelayService
                    ToolRelayService.cancel_agent(
                        conversation_id, _target or "")
                except Exception as _tc:
                    logger.debug(
                        "[agent:%s] tool relay cancel failed: %s",
                        conversation_id[:8], _tc)
                with self._conv_gen_lock:
                    self._conv_generation[_agent_key] = (
                        self._conv_generation.get(_agent_key, 0) + 1)
                with self._active_contexts_lock:
                    self._active_claude_client.pop(_agent_key, None)
                    self._active_contexts.pop(_agent_key, None)
                    self._active_turns.pop(_agent_key, None)
                _fast_restart_after_preempt = True
                _already_active = False

            if (not _active_client and _active_turn
                    and (_user_text or _attachments_body)
                    and _modes_match):
                # The thread exists, but the provider client is not currently
                # published to _active_claude_client. This can happen while the
                # worker is between context prep and provider registration, or
                # while a CLI provider live session is still settling. Bumping
                # the generation here cancels the running worker and makes CLI
                # providers tear down their live container. Queue instead: the
                # active turn will drain the message or the poller will wake the
                # agent after the turn completes.
                logger.info(
                    "[agent:%s] active turn not preemptable yet — queuing for next drain",
                    conversation_id[:8])
                # One case is not "not yet": a captured tmux turn. The CC
                # interactive event service registers _active_turns for work
                # Claude Code started on its own (a background-task result
                # landing in its container), with no streaming worker, no
                # context and no client — so this branch holds for the whole
                # turn, not for a brief settling window. Queuing there means
                # the message reaches nothing while the tmux is visibly
                # working. The live container is still typeable: type into it.
                if self._deliver_to_captured_tmux(
                        conversation_id, _target, _user_text,
                        attachments=_attachments_body, user_id=_uid,
                        interrupt=not _no_interrupt):
                    ack = json.dumps({
                        "status": "accepted",
                        "conversation_id": conversation_id,
                        "message_count": _ack_message_count(),
                        "server_start_time": SERVER_START_TIME,
                        "wait_for_done": False})
                    flowfile.set_content(ack.encode("utf-8"))
                    flowfile.set_attribute("agent.conversation_id", conversation_id)
                    return [flowfile]

            if _fast_restart_after_preempt:
                # The stale/preempted worker has been generation-cancelled and
                # this same FlowFile will seed the fresh loop below. Do not also
                # enqueue it: that would make the new loop wait for a
                # PendingQueue drain and can duplicate the same msg_id.
                flowfile.set_attribute("agent.fast_restart_after_preempt", "true")
            else:
                # Queue this user message in the agent's PendingQueue —
                # the active turn will drain at its end, or a wake will
                # fire if the turn somehow ended before we got here.
                _queue_pending_user(source="http")
                ack = json.dumps({"status": "queued", "conversation_id": conversation_id,
                                  "message_count": _ack_message_count(),
                                  "server_start_time": SERVER_START_TIME,
                                  "wait_for_done": False})
                flowfile.set_content(ack.encode("utf-8"))
                flowfile.set_attribute("agent.conversation_id", conversation_id)
                return [flowfile]

        # Mark active before context preparation. Active Agents is a PawFlow
        # execution-state panel, so it must stay correct while compact/context
        # loading runs before _run_agent_loop pushes _active_contexts.
        _active_agent_guess = _target
        if not _active_agent_guess and conversation_id:
            try:
                _ares = ConversationStore.instance().get_extra(
                    conversation_id, "active_resources") or {}
                _active_agent_guess = _ares.get("agent", "") or ""
            except Exception:
                logger.debug("exception suppressed", exc_info=True)
        _active_turn_key = (
            f"{conversation_id}:{_active_agent_guess}"
            if _active_agent_guess else conversation_id
        )
        _active_turn_started = time.time()
        _active_turn_owner_id = (
            flowfile.get_attribute("agent.run_handle") or uuid.uuid4().hex)
        _gen_key = f"{conversation_id}:{_target}" if _target else conversation_id
        with self._conv_gen_lock:
            _starting_generation = self._conv_generation.get(_gen_key, 0)
        with self._active_lock:
            self._active_conversations[conversation_id] = self._active_conversations.get(conversation_id, 0) + 1
            self._user_active_conversations.add(conversation_id)
        with self._active_contexts_lock:
            self._active_turns[_active_turn_key] = {
                "conversation_id": conversation_id,
                "agent_name": _active_agent_guess,
                "turn_id": flowfile.get_attribute("agent.request_msg_id") or "",
                "started_at": _active_turn_started,
                "status": "preparing",
                "message_preview": _user_text[:160],
                "generation": _starting_generation,
                "owner_id": _active_turn_owner_id,
                "owner_type": "streaming_worker",
                # Run-handle granularity (B1-O): the worker's owner id IS
                # the run handle — the same value reaches the loop ctx, the
                # in-flight tool ledger and targeted force-stops.
                "run_handle": _active_turn_owner_id,
            }
        # Registered from the very first marker: a successor still in
        # preparation already COEXISTS with its zombie in the run registry
        # — a handle-targeted stop can never mistake one for the other.
        type(self).register_agent_run(
            conversation_id, _active_agent_guess, _active_turn_owner_id)

        if _target:
            bus.publish_event(conversation_id, "thinking", {
                "conversation_id": conversation_id, "agent_name": _target,
                "turn_id": flowfile.get_attribute("agent.request_msg_id") or "",
            })

        # Clone flowfile for background thread (main thread overwrites with ack)
        from core import FlowFile as _FF
        _bg_ff = _FF(content=flowfile.get_content(),
                      attributes=dict(flowfile.attributes))

        # Background thread: prepare context (may compact), then run agent loop
        def _bg_streaming():
            nonlocal _active_turn_key
            logger.info("[agent:%s] bg_streaming started for %s",
                        conversation_id[:8], _target or "(default)")
            try:
                ctx = self._prepare_agent_context(_bg_ff)
            except Exception as e:
                logger.error("[agent:%s] prepare_context failed: %s",
                             conversation_id[:8], e, exc_info=True)
                # Resolve agent name for error events
                _err_agent = _target
                if not _err_agent:
                    try:
                        _ares = ConversationStore.instance().get_extra(
                            conversation_id, "active_resources") or {}
                        _err_agent = _ares.get("agent", "")
                    except Exception:
                        logger.debug("exception suppressed", exc_info=True)
                bus.publish_event(conversation_id, "compact_progress", {
                    "stage": "error", "error": str(e),
                })
                bus.publish_event(conversation_id, "error_event", {
                    "message": f"Context preparation failed: {e}",
                    "agent_name": _err_agent,
                })
                bus.publish_event(conversation_id, "done", {
                    "agent_name": _err_agent, "response": "",
                    "finish_reason": "error",
                })
                self._decrement_active(conversation_id, {
                    "active_agent_name": _err_agent or _active_agent_guess,
                    "_active_turn_key": _active_turn_key,
                    "_active_turn_owner_id": _active_turn_owner_id,
                })
                return

            _resolved_agent = ctx.get("active_agent_name", "") or _active_agent_guess
            _resolved_turn_key = (
                f"{conversation_id}:{_resolved_agent}"
                if _resolved_agent else conversation_id
            )
            ctx["_generation"] = _starting_generation
            ctx["_gen_key"] = _gen_key
            ctx["_active_turn_key"] = _active_turn_key
            ctx["_active_turn_owner_id"] = _active_turn_owner_id
            ctx["run_handle"] = _active_turn_owner_id

            if not self._is_current_generation(_gen_key, _starting_generation):
                logger.info(
                    "[agent:%s] abandoning preempted preparing turn for %s",
                    conversation_id[:8], _resolved_agent or "default")
                self._decrement_active(conversation_id, ctx)
                return

            _preparing_superseded = False
            with self._active_contexts_lock:
                _current_turn = self._active_turns.get(_active_turn_key)
                _current_owner = (
                    _current_turn.get("owner_id")
                    if isinstance(_current_turn, dict) else None)
                if (_current_owner and
                        _current_owner != _active_turn_owner_id):
                    _preparing_superseded = True
                else:
                    _turn = self._active_turns.pop(_active_turn_key, None) or {}
                    _turn.update({
                        "conversation_id": conversation_id,
                        "agent_name": _resolved_agent,
                        "started_at": _turn.get("started_at", _active_turn_started),
                        "status": "thinking",
                        "message_preview": _turn.get("message_preview", _user_text[:160]),
                        "max_rounds": ctx.get("max_rounds", 0),
                        "active_llm_provider": ctx.get(
                            "active_llm_provider", ""),
                        "generation": _starting_generation,
                    })
                    self._active_turns[_resolved_turn_key] = _turn
            if _preparing_superseded:
                logger.info(
                    "[agent:%s] preparing worker superseded before context install",
                    conversation_id[:8])
                self._decrement_active(conversation_id, ctx)
                return
            _active_turn_key = _resolved_turn_key
            ctx["_active_turn_key"] = _active_turn_key

            self._streaming_agent_loop(ctx, conversation_id, bus)

        # Start poller if configured
        poll_interval = int(self.config.get("poll_interval", 0))
        if poll_interval > 0 and not self._poller_started:
            self._poller_started = True
            threading.Thread(
                target=self._poll_conversations, args=(poll_interval,),
                daemon=True, name="agent-poller").start()
            logger.info(f"Agent poller started (interval={poll_interval}s)")

        _ack_started = _t_stream.monotonic()
        ack = json.dumps({"status": "accepted", "conversation_id": conversation_id,
                          "message_count": _ack_message_count(),
                          "server_start_time": SERVER_START_TIME,
                          "run_handle": _active_turn_owner_id})
        _stream_step("ack_message_count", _ack_started)
        _stream_mark("ack_built")
        flowfile.set_content(ack.encode("utf-8"))
        flowfile.set_attribute("agent.conversation_id", conversation_id)
        flowfile.set_attribute("agent.streaming", "true")
        _stream_mark("before_thread_start")
        def _bg_streaming_after_ack():
            if _ACK_BG_START_DELAY_SECONDS > 0:
                time.sleep(_ACK_BG_START_DELAY_SECONDS)
            _bg_streaming()

        thread = threading.Thread(
            target=_bg_streaming_after_ack, daemon=True,
            name=_thread_name)
        _thread_started = _t_stream.monotonic()
        thread.start()
        _stream_step("thread_started", _thread_started)
        logger.info("[agent:%s] bg thread started: %s", conversation_id[:8], _thread_name)
        return [flowfile]
