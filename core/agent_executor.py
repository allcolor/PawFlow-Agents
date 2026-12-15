"""SubAgentExecutor — Lightweight agent loop for sub-agent execution.

Used by the main AgentLoopTask to:
- Spawn sub-agents in parallel (delegate tool)

Each sub-agent runs its own tool-use loop with:
- Its own system prompt (from ResourceStore agent definition)
- A configurable subset of tools
- Optional, explicitly configured depth limits
- Result aggregation for parallel execution
"""

import copy
import json
import logging
import re
import uuid
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor, Future
from sys import maxsize
from threading import Lock
from typing import Any, Callable, Dict, List, Optional

from core.llm_client import (
    LLMClient, LLMMessage, LLMResponse, LLMToolDefinition, LLMToolCall, unwrap_mcp_tool,
)
from core.tool_registry import ToolRegistry
from core._agent_executor_base import (  # noqa: F401 -- re-exported (invariant 1)
    AgentResult,
    AgentTask,
    MAX_GLOBAL_DEPTH,
    _cancelled_lock,
    _cancelled_tasks,
    _clear_cancelled,
    _get_depth,
    _is_cancelled,
    _set_depth,
    cancel_sub_agent_task,
    drain_live_delegate_messages,
    get_finished_delegate,
    get_live_delegate,
    list_finished_delegates,
    list_live_delegates,
    queue_live_delegate_message,
    record_finished_delegate,
    register_live_delegate,
    unregister_live_delegate,
)
from core._agent_executor_loop import _SubAgentExecutorLoopMixin

logger = logging.getLogger(__name__)

_active_sub_conversations: set[str] = set()
_active_sub_conversations_lock = Lock()
_inbox_receipt_ids = re.compile(
    r"^--- #\d+ [^\r\n]*? msg_id=([^\s,]+)(?:, chars [^\r\n]*)? ---\r?$",
    re.MULTILINE,
)


class SubAgentExecutor(_SubAgentExecutorLoopMixin):
    """Execute sub-agent loops with tool use, parallel spawning, and depth control.

    This is NOT a singleton — each main agent loop creates its own instance
    with the appropriate LLM client and tool registry.
    """

    def __init__(
        self,
        client: LLMClient,
        registry: ToolRegistry,
        *,
        max_workers: int = 4,
        default_max_iterations: int = 0,
        default_timeout: int = 0,
        client_resolver: Optional[Callable] = None,
        on_event: Optional[Callable] = None,
    ):
        self._client = client
        self._registry = registry
        self._client_resolver = client_resolver  # (service_id, user_id) -> (LLMClient, svc)
        self._on_event = on_event  # (event_type, data_dict) callback
        self._max_workers = max_workers
        self._default_max_iterations = default_max_iterations
        self._default_timeout = default_timeout
        # Track pending async results
        self._pending: Dict[str, Future] = {}
        self._results: Dict[str, AgentResult] = {}
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="sub-agent",
        )

    def shutdown(self):
        """Shutdown the thread pool."""
        self._pool.shutdown(wait=False)

    def _ensure_display_trace(self, task: AgentTask) -> bool:
        """Persist an acknowledged delegate before its worker is submitted."""
        if (task.internal or not task.parent_conversation_id
                or getattr(task, "_display_trace_created", False)):
            return bool(getattr(task, "_display_trace_created", False))
        try:
            from core.conversation_store import ConversationStore
            ConversationStore.instance().create_display_trace(
                task.parent_conversation_id, task.id,
                source={
                    "name": task.agent_name,
                    "parent_agent": task.source_agent or "",
                    "task_id": task.id,
                    "depth": _get_depth() + 1,
                    "delegate_tc_id": task.delegate_tc_id,
                    "source_task_id": task.source_task_id,
                    "message": task.message,
                    "llm_service": task.llm_service,
                },
                user_id=task.user_id,
            )
            task._display_trace_created = True
            return True
        except Exception as exc:
            logger.debug("Failed to create display trace: %s", exc)
            return False

    def _finish_display_trace(self, task: AgentTask,
                              result: AgentResult) -> bool:
        """Persist one terminal event for every acknowledged delegate."""
        if (getattr(task, "_display_trace_finished", False)
                or not self._ensure_display_trace(task)):
            return False
        entry = {
            "type": "done", "status": result.status,
            "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
            "iterations": result.iterations,
            "tools_called": result.tools_called,
            "model": result.model, "error": result.error,
        }
        if result.question:
            entry["question"] = result.question[:500]
        try:
            from core.conversation_store import ConversationStore
            ConversationStore.instance().append_display_trace(
                task.parent_conversation_id, task.id, entry,
                content_update=(
                    result.response or result.question or result.error or ""
                ),
            )
            task._display_trace_finished = True
            return True
        except Exception as exc:
            logger.debug("Failed to append done trace: %s", exc)
            return False

    # ── Single agent execution ────────────────────────────────────────

    def execute_agent(self, task: AgentTask) -> AgentResult:
        """Execute a single sub-agent synchronously.

        Runs a tool-use loop until the agent produces a final response, the
        user cancels it, or an explicitly configured positive limit is hit.
        """
        current_depth = _get_depth()
        effective_max = max(0, int(task.max_depth or 0))
        self._ensure_display_trace(task)

        if effective_max > 0 and current_depth >= effective_max:
            result = AgentResult(
                task_id=task.id,
                agent_name=task.agent_name,
                error=f"Max agent depth ({effective_max}) reached — "
                      f"cannot spawn deeper agents",
                status="error",
            )
            self._finish_display_trace(task, result)
            return result

        child_id = (
            f"{task.parent_conversation_id}::task::{task.id}"
            if task.parent_conversation_id and not task.ephemeral
            and task.context_mode != "full" else "")
        storage_key = ""
        if child_id:
            from core.conversation_store import ConversationStore
            storage_key = ConversationStore._safe_name(child_id)
            with _active_sub_conversations_lock:
                if storage_key in _active_sub_conversations:
                    return AgentResult(
                        task_id=task.id, agent_name=task.agent_name, status="error",
                        error="This delegate task ID already has an active turn.")
                _active_sub_conversations.add(storage_key)

        _set_depth(current_depth + 1)
        try:
            try:
                history = self._load_delegate_history(task, child_id) if child_id else None
            except (PermissionError, ValueError) as exc:
                result = AgentResult(
                    task_id=task.id, agent_name=task.agent_name, status="error",
                    error=str(exc))
                self._finish_display_trace(task, result)
                return result
            return self._run_agent_loop(task, child_id, history)
        finally:
            _set_depth(current_depth)
            if storage_key:
                with _active_sub_conversations_lock:
                    _active_sub_conversations.discard(storage_key)

    @staticmethod
    def _load_delegate_history(task: AgentTask, cid: str) -> list[LLMMessage] | None:
        """Bind a reusable child to the user, caller and target before loading.

        The history is the target's stored (compacted) context, or, before it
        has one, a bounded tail of the child conversation: never the whole
        child transcript.
        """
        from core.conversation_store import ConversationStore
        from tasks.ai.agent_compaction import COMPACT_TAIL_MESSAGES
        from tasks.ai.agent_serialization import AgentSerializationMixin

        store = ConversationStore.instance()
        route = {"parent": task.parent_conversation_id, "task": task.id,
                 "caller": store._canon_agent(task.source_agent),
                 "target": store._canon_agent(task.agent_name)}
        with store._get_conv_lock(cid):
            exists = store.exists(cid)
            if exists and store.resolve_owner(cid) != task.user_id:
                raise PermissionError("This delegate task ID belongs to another user.")
            saved_route = store.get_extra(cid, "delegate_context_owner") if exists else None
            if saved_route is not None and (saved_route != route or not task.persist):
                raise PermissionError(
                    "This task ID is reserved for its persistent delegate caller and target.")
            if not task.persist:
                return None
            if saved_route is None:
                if exists and store.message_count(cid):
                    raise PermissionError(
                        "This task ID already has unbound conversation history. Use a new task ID.")
                if not exists:
                    store.save(cid, [], user_id=task.user_id)
                if not store.set_extra(cid, "delegate_context_owner", route):
                    raise ValueError("Could not initialize the persistent delegate conversation.")
                return None
            rows = store.load_agent_context(cid, task.agent_name)
            if rows is None:
                page = store.load_page(cid, limit=COMPACT_TAIL_MESSAGES,
                                       user_id=task.user_id) or {}
                rows = page.get("messages") or []

        return AgentSerializationMixin()._deserialize_messages(
            rows, conversation_id=cid)

    @staticmethod
    def _save_delegate_turn(task: AgentTask, cid: str, messages, history,
                            submitted_items: list[dict], persisted_seq: int) -> None:
        """Append only this turn's real messages, leaving session extras intact."""
        from core.conversation_store import ConversationStore
        from tasks.ai.agent_serialization import AgentSerializationMixin

        store = ConversationStore.instance()
        # Reverse iteration flushes buffered writes before reading the suffix.
        saved = store.load_transcript_seq_range(cid, persisted_seq + 1, maxsize)
        saved_final = next((row for row in reversed(saved)
                            if row.get("role") in {"user", "assistant", "tool"}), {})
        if (saved_final.get("role") == "assistant"
                and saved_final.get("content") == messages[-1].content):
            messages = messages[:-1]
        saved_calls = {row["tool_call_id"]: unwrap_mcp_tool(
                           row.get("tool_name") or row.get("name") or "",
                           row.get("arguments") or {})[0]
                       for row in saved if row.get("role") == "tool_call"
                       and row.get("tool_call_id")}
        saved_results = [row for row in saved if row.get("role") == "tool"]
        saved_result_ids = {row.get("tool_call_id") for row in saved_results}
        inbox_calls = {call_id for call_id, name in saved_calls.items() if name == "read_inbox"}
        previous_ids = {msg.msg_id for msg in history or ()}
        new_messages = []
        for msg in messages:
            source = msg.source or {}
            if (msg.msg_id in previous_ids or msg.role == "system"
                    or source.get("type") in {"context", "ephemeral"}
                    or (source.get("type"), source.get("name")) == ("system", "inbox")):
                continue
            if msg.tool_calls:
                inbox_calls.update(
                    call.id for call in msg.tool_calls
                    if unwrap_mcp_tool(call.name, call.arguments or {})[0] == "read_inbox")
                tool_calls = [call for call in msg.tool_calls if call.id not in saved_calls]
                if len(tool_calls) != len(msg.tool_calls):
                    if not tool_calls and not (msg.content or msg.thinking):
                        continue
                    msg = copy.copy(msg)
                    msg.tool_calls = tool_calls
            if msg.role == "tool" and msg.tool_call_id in saved_result_ids:
                continue
            new_messages.append(msg)
        if submitted_items:
            # A CLI may consume the inbox through its own tools. Reuse any
            # native receipt in the transcript and preserve the submitted text
            # once when the provider exposed only a terminal answer.
            payloads = [msg.text_content for msg in new_messages if msg.role == "tool"
                        and msg.tool_call_id in inbox_calls]
            payloads.extend(str(row.get("content") or "") for row in saved_results
                            if row.get("tool_call_id") in inbox_calls)
            delivered = {msg_id for text in payloads for msg_id in _inbox_receipt_ids.findall(text)}
            new_messages[:0] = [
                LLMMessage(
                    role="user", content=item["content"], msg_id=item["msg_id"],
                    timestamp=item["ts"], conversation_id=cid,
                    source={**(item.get("source") or {}), "visibility": "target_only"})
                for item in submitted_items if item["msg_id"] not in delivered
            ]
        rows = AgentSerializationMixin()._serialize_messages(new_messages)
        items = []
        for row in rows:
            if row["role"] == "user":
                row["source"] = {**(row.get("source") or {}),
                                 "target_agent": task.agent_name}
            items.append({"msg": row, "agent_name": task.agent_name,
                          "user_id": task.user_id})
        if items:
            store.append_messages_if_absent(cid, items)

    def _emit(self, event_type: str, data: Dict[str, Any]):
        """Emit an event via the on_event callback if set."""
        if self._on_event:
            try:
                self._on_event(event_type, data)
            except Exception:
                logger.debug("on_event callback failed for %s", event_type)

    def _build_initial_context(self, task, sys_prompt, user_source,
                                sub_conv_id: str = "", *,
                                submitted_items: list[dict] | None = None):
        """Build initial messages for a sub-agent based on context_mode."""
        _cid = sub_conv_id or task.parent_conversation_id
        if not _cid:
            # Orphan sub-agent (tests / standalone execution with no
            # parent conv) — mint an ephemeral cid so the LLMMessage
            # invariant holds. Messages aren't persisted anyway.
            from core.conversation_store import ConversationStore
            _cid = ConversationStore.instance().generate_id()
        messages = [LLMMessage(role="system", content=sys_prompt,
                                conversation_id=_cid)]
        if task.source_agent and not task.internal:
            from core import agent_inbox
            from core.llm_client import stamp_message
            deliveries = []
            if task.context_messages:
                context = [asdict(cm) if isinstance(cm, LLMMessage) else cm
                           for cm in task.context_messages]
                deliveries.append(("delegate_message", json.dumps(context, ensure_ascii=False)))
            deliveries.append(("delegate_message", task.message))
            for kind, content in deliveries:
                payload = stamp_message({
                    "role": "user", "content": content, "source": user_source,
                }, _cid)
                if not agent_inbox.enqueue_item(
                        _cid, task.agent_name, payload, kind, task.source_agent):
                    raise RuntimeError("Delegate inbox rejected the task delivery")
                if submitted_items is not None:
                    submitted_items.append(payload)
            notice = agent_inbox.take_notice(_cid, task.agent_name)
            if notice:
                messages.append(LLMMessage(
                    role="user", content=notice,
                    source={"type": "system", "name": "inbox",
                            "target_agent": task.agent_name, "visibility": "target_only"},
                    conversation_id=_cid))
            return messages
        # Inject context messages if provided
        if task.context_messages:
            for cm in task.context_messages:
                if isinstance(cm, LLMMessage):
                    messages.append(copy.copy(cm))
                elif isinstance(cm, dict):
                    messages.append(LLMMessage(
                        role=cm.get("role", "user"),
                        content=cm.get("content", ""),
                        conversation_id=_cid,
                    ))
        # Add the actual task message
        messages.append(LLMMessage(role="user", content=task.message,
                                   source=user_source,
                                   conversation_id=_cid))
        return messages

    def _build_tools(
        self, whitelist: Optional[List[str]],
    ) -> tuple:
        """Build tool definitions and handler map, optionally filtered."""
        handlers = {}
        defs = []
        available = list(self._registry.list_tools())
        if not any(h.name == "read_inbox" for h in available):
            from core.handlers.inbox import ReadInboxHandler
            available.append(ReadInboxHandler())
        for h in available:
            if (whitelist is not None and h.name not in whitelist
                    and h.name != "read_inbox"):
                continue
            handlers[h.name] = h
            defs.append(LLMToolDefinition(
                name=h.name,
                description=h.description,
                parameters=h.parameters_schema,
            ))
        return defs, handlers

    def _execute_tool(
        self, tc: LLMToolCall, handlers: Dict,
        agent_name: str = "",
        conversation_id: str = "",
        user_id: str = "",
        read_only: bool = False,
    ) -> str:
        """Execute a single tool call with per-agent approval gate."""
        # Canonicalize BEFORE any decision: the gate must judge the tool that
        # actually runs, with the arguments that actually run. Two ways this
        # used to diverge here: a wrapper name (use_tool) reached the policy
        # tables instead of its inner tool, and JSON-string arguments reached
        # them as no arguments at all - the content-aware checks then scanned
        # nothing while registry.execute parsed the same string and ran the
        # real command.
        from core.llm_client import unwrap_mcp_tool
        from core.tool_json import (
            parse_tool_arguments, tool_argument_parse_error)
        if isinstance(tc.arguments, str):
            _parsed = parse_tool_arguments(
                tc.arguments, tool_name=tc.name, provider="subagent-gate")
            _parse_err = tool_argument_parse_error(_parsed)
            if _parse_err:
                return _parse_err
            tc.arguments = _parsed
        tool_name, arguments = unwrap_mcp_tool(tc.name, tc.arguments or {})
        if not isinstance(arguments, dict):
            arguments = tc.arguments if isinstance(tc.arguments, dict) else {}
        if tool_name == "catchUp":
            from core.handlers.catchup import CatchUpHandler
            from core.tool_authorization import gate_for_runtime
            from core.tool_approval import ToolApprovalGate
            if read_only and not ToolApprovalGate.is_advisor_read_only_allowed(
                    tool_name, arguments):
                return "Error: catchUp is blocked for this read-only advisor."
            gate = gate_for_runtime(
                tool_name=tool_name, arguments=arguments, user_id=user_id,
                conversation_id=conversation_id, agent_name=agent_name, runtime="sub-agent")
            if gate:
                return gate
            reader = CatchUpHandler()
            reader.set_conversation_id(conversation_id)
            reader.set_source_agent(agent_name)
            reader.set_user_id(user_id)
            return reader.execute(arguments)
        if tool_name == "read_inbox":
            # Registry handlers are shared across concurrent delegates. Bind a
            # fresh reader to this run, including wrapped use_tool calls.
            from core.handlers.inbox import ReadInboxHandler
            reader = ReadInboxHandler()
            reader.set_conversation_id(conversation_id)
            reader.set_agent_name(agent_name)
            reader.set_source_agent(agent_name)
            reader.set_user_id(user_id)
            return reader.execute(arguments)
        if read_only:
            from core.tool_approval import ToolApprovalGate
            if not ToolApprovalGate.is_advisor_read_only_allowed(
                    tool_name, arguments):
                return (f"Error: Tool '{tool_name}' is blocked for this "
                        "read-only advisor.")
        handler = handlers.get(tc.name)
        if read_only and handler is None:
            return (f"Error: Tool '{tool_name}' was not exposed to this "
                    "read-only advisor.")
        if handler is None:
            return self._registry.execute(tc.name, tc.arguments)
        # Set agent identity for ownership tracking (ManageResourceHandler)
        if agent_name and hasattr(handler, 'set_agent_name'):
            handler.set_agent_name(agent_name)
        # Policy gating interim rule: a bound gate fails closed here until the
        # sub-agent runtime is wired to core.tool_authorization (WP6).
        if conversation_id and not read_only:
            from core.tool_authorization import gate_for_runtime
            _gate = gate_for_runtime(
                tool_name=tool_name, arguments=arguments, user_id=user_id,
                conversation_id=conversation_id, agent_name=agent_name, runtime="sub-agent")
            if _gate:
                return _gate
            if _gate == "":
                return self._registry.execute(tc.name, tc.arguments)
        # Permission check (per-agent scoped)
        if conversation_id and not read_only:
            try:
                from core.conversation_store import ConversationStore
                _perm_mode = ConversationStore.instance().get_extra(
                    conversation_id, "permission_mode") or "default"
                if _perm_mode != "auto":
                    from core.tool_approval import ToolApprovalGate
                    if (ToolApprovalGate.normalize_tool_name(tool_name)
                            not in ToolApprovalGate.EXEMPT_TOOLS):
                        approval = ToolApprovalGate.check(
                            tool_name,
                            f"{tool_name}({json.dumps(arguments)[:200]})",
                            conversation_id, user_id,
                            arguments=arguments,
                            agent_name=agent_name,
                        )
                        if approval != "approved":
                            return f"Error: Tool '{tool_name}' was {approval} by the user."
            except Exception as e:
                logger.debug("Sub-agent approval check failed: %s", e)
        return self._registry.execute(tc.name, tc.arguments)

    @staticmethod
    def _call_subagent_llm(client, *, stream=False, cancel_check=None, **kwargs):
        """Keep CLI context state on this run's clone; rebuild before submission."""
        from copy import deepcopy
        from core.llm_client import ColdStartRequired, DeltaContextRequired
        from core._llm_types import INTERACTIVE_CLI_PROVIDERS

        provider = getattr(client, "provider", "")
        stateful_cli = isinstance(provider, str) and provider in (
            INTERACTIVE_CLI_PROVIDERS | {"claude-code", "codex-app-server", "gemini", "opencode"})
        call = client.complete_stream if stream else client.complete
        rebuilt = set()
        while True:
            if cancel_check is not None and cancel_check():
                from tasks.ai.agent_exceptions import AgentCancelled
                raise AgentCancelled()
            try:
                # The provider builds its native delta from this archive when
                # the marker is set; a cold launch receives the full context.
                call_kwargs = kwargs
                if stateful_cli:
                    # Native image extraction mutates messages before the guard.
                    # Keep the archive intact for a context rebuild or later turn.
                    call_kwargs = {**kwargs, "messages": deepcopy(kwargs["messages"])}
                response = call(**call_kwargs)
                if stateful_cli and not kwargs.get("call_ephemeral_stream", False):
                    client._pawflow_context_is_delta = True
                return response
            except (ColdStartRequired, DeltaContextRequired) as exc:
                if not stateful_cli or type(exc) in rebuilt:
                    raise
                # These guards run before any prompt submission. Ordinary
                # provider errors must escape without replaying the request.
                rebuilt.add(type(exc))
                client._pawflow_context_is_delta = isinstance(exc, DeltaContextRequired)

    def _force_synthesis(
        self, messages: List[LLMMessage], model: str,
        call_kwargs: Optional[Dict[str, Any]] = None,
        *, client=None, cancel_check=None,
    ) -> LLMResponse:
        """Force a final response when max iterations reached."""
        # Inherit conv_id from the last message (all must share it).
        _cid = next(
            (m.conversation_id for m in reversed(messages)
             if getattr(m, "conversation_id", "")), "")
        messages.append(LLMMessage(
            role="user",
            content=(
                "[System: Maximum iterations reached. Provide your final "
                "response now. Synthesize all information gathered. "
                "Do NOT call any more tools.]"
            ),
            conversation_id=_cid,
        ))
        try:
            return self._call_subagent_llm(client if client is not None else self._client,
                cancel_check=cancel_check,
                messages=messages,
                model=model or None,
                temperature=0.7,
                max_tokens=0,
                tools=None,
                **(call_kwargs or {}),
            )
        except Exception as e:
            if cancel_check is not None and cancel_check():
                raise
            logger.error("Sub-agent synthesis failed: %s", e)
            return LLMResponse(content=f"[Synthesis failed: {e}]", finish_reason="error")

    # ── Parallel spawning ─────────────────────────────────────────────

    def spawn(
        self, tasks: List[AgentTask], wait: bool = True,
        on_bg_complete: Optional[Callable] = None,
    ) -> List[AgentResult]:
        """Spawn multiple sub-agents, optionally waiting for all to complete.

        Args:
            tasks: List of AgentTask to execute.
            wait: If True, block until all complete and return results.
                  If False, return immediately with pending results.
            on_bg_complete: Callback(AgentResult, AgentTask) called when a
                  background task (wait=False) finishes. Used to inject
                  results into the parent conversation.

        Returns:
            List of AgentResult (completed if wait=True, pending if wait=False).
        """
        futures = {}
        for task in tasks:
            self._ensure_display_trace(task)
            future = self._pool.submit(self.execute_agent, task)
            futures[task.id] = future
            with self._lock:
                self._pending[task.id] = future

        if not wait:
            # Attach completion callbacks for background notification
            if on_bg_complete:
                for task in tasks:
                    fut = futures[task.id]
                    def _on_done(f, _task=task):
                        try:
                            result = f.result(timeout=0)
                        except Exception as e:
                            result = AgentResult(
                                task_id=_task.id, agent_name=_task.agent_name,
                                error=str(e), status="error",
                            )
                        try:
                            on_bg_complete(result, _task)
                        except Exception:
                            logger.debug("on_bg_complete callback failed for %s", _task.id)
                    fut.add_done_callback(_on_done)
            return [
                AgentResult(task_id=t.id, agent_name=t.agent_name, status="pending")
                for t in tasks
            ]

        # Wait for all to complete. Tools have NO timeout — delegate is
        # a tool, so we wait indefinitely for the sub-agent to finish.
        # Only real exceptions propagate here (cancellation, crash).
        results = []
        for task in tasks:
            future = futures[task.id]
            try:
                result = future.result()
            except Exception as e:
                logger.exception(
                    "[sub-agent:%s] future raised: task_id=%s",
                    task.agent_name, task.id)
                _err = str(e) or f"{type(e).__name__} (no message)"
                result = AgentResult(
                    task_id=task.id,
                    agent_name=task.agent_name,
                    error=_err,
                    status="error",
                )
            results.append(result)
            with self._lock:
                self._results[task.id] = result
                self._pending.pop(task.id, None)

        return results

    def get_results(self, task_ids: List[str]) -> List[AgentResult]:
        """Get results for previously spawned tasks.

        Returns completed results or pending status for each task ID.
        """
        results = []
        for tid in task_ids:
            with self._lock:
                # Already completed?
                if tid in self._results:
                    results.append(self._results[tid])
                    continue
                # Still pending?
                future = self._pending.get(tid)

            if future is None:
                results.append(AgentResult(
                    task_id=tid, agent_name="unknown",
                    error=f"No task found with id '{tid}'",
                    status="error",
                ))
            elif future.done():
                try:
                    result = future.result(timeout=0)
                except Exception as e:
                    result = AgentResult(
                        task_id=tid, agent_name="unknown",
                        error=str(e), status="error",
                    )
                with self._lock:
                    self._results[tid] = result
                    self._pending.pop(tid, None)
                results.append(result)
            else:
                results.append(AgentResult(
                    task_id=tid, agent_name="unknown",
                    status="running",
                ))

        return results



def resolve_agent_task(
    agent_name: str, message: str, user_id: str,
    conversation_id: str = "",
    extra_skills: list = None,
) -> AgentTask:
    """Resolve an agent instance name to an AgentTask.

    Looks up the instance in conv_agents, loads the definition from the
    repository, and resolves expressions in the prompt with instance params.
    Supports nickname resolution and case-insensitive matching.
    Raises KeyError if agent not found.
    """
    from core.expression import resolve_value
    from core.conv_agent_config import (
        get_all_agent_configs, get_agent_config, flatten_agent_params,
    )
    if not conversation_id:
        raise KeyError(
            f"Agent '{agent_name}' cannot be delegated to without a "
            f"conversation \u2014 an agent's llm_service lives on the "
            f"conv_agents link.")

    # 1) Resolve instance name: case-insensitive + nickname lookup
    # Sub-conversations (::task::/::task_verify::/::delegate::) carry no
    # conv_agents roster of their own — fall back to the parent
    # conversation, like every scoped chain does.
    from core.service_registry import _parent_conversation_id
    _cfg_cid = conversation_id
    _resolved_name = None
    for _cand_cid in dict.fromkeys(
            (conversation_id, _parent_conversation_id(conversation_id))):
        if not _cand_cid:
            continue
        _all_configs = get_all_agent_configs(_cand_cid)
        if agent_name in _all_configs:
            _resolved_name = agent_name
        else:
            _needle = agent_name.lower()
            for _k in _all_configs:
                if isinstance(_k, str) and _k.lower() == _needle:
                    _resolved_name = _k
                    break
        # Nickname resolution
        if _resolved_name is None:
            try:
                from core.conversation_store import ConversationStore
                nicknames = ConversationStore.instance().get_extra(
                    _cand_cid, "agent_nicknames") or {}
                for real_name, nick in nicknames.items():
                    if nick.lower() == agent_name.lower():
                        _resolved_name = real_name
                        break
                if _resolved_name is None:
                    for real_name in nicknames:
                        if real_name.lower() == agent_name.lower():
                            _resolved_name = real_name
                            break
            except Exception:
                logger.debug("exception suppressed", exc_info=True)
        if _resolved_name is not None:
            _cfg_cid = _cand_cid
            break
    if _resolved_name is None:
        raise KeyError(
            f"Agent '{agent_name}' is not in conversation "
            f"'{conversation_id}'. Add it first before delegating.")
    agent_name = _resolved_name

    # 2) Get instance config and load definition from repo
    acfg = get_agent_config(_cfg_cid, agent_name)
    _def_name = acfg.get("definition") or ""
    if not _def_name:
        raise KeyError(
            f"Agent '{agent_name}' is in conversation "
            f"'{conversation_id}' but has no `definition` configured. "
            f"Every instance must explicitly reference a definition.")
    llm_svc = resolve_value(acfg.get("llm_service", ""), owner=user_id,
                            conversation_id=conversation_id) or ""
    if not llm_svc:
        raise KeyError(
            f"Agent '{agent_name}' is in conversation "
            f"'{conversation_id}' but has no llm_service configured.")

    from core.resource_store import ResourceStore
    agent_def = ResourceStore.instance().get_any(
        "agent", _def_name, user_id, conversation_id=conversation_id)
    if agent_def is None:
        raise KeyError(
            f"Definition '{_def_name}' for agent '{agent_name}' not found")

    # 3) Resolve prompt with instance params
    _raw_prompt = agent_def.get("prompt", "You are a helpful assistant.")
    _inst_params = acfg.get("params") or {}
    if _inst_params:
        from core.expression import resolve_expression
        _flat = flatten_agent_params(agent_name, _inst_params)
        _sys_prompt = resolve_expression(
            _raw_prompt, parameters=_flat,
            owner=user_id, conversation_id=conversation_id)
    else:
        _sys_prompt = _raw_prompt

    # 4) Advertise skills. Full skill prompts are loaded lazily through
    # load_skill; the conversation instance is the persistent source of truth.
    _assigned_skills = acfg.get("assigned_skills") or []
    _all_skills = list(_assigned_skills) + list(extra_skills or [])
    if _all_skills:
        from core.skill_resolver import inject_available_skills_into_prompt
        _sys_prompt = inject_available_skills_into_prompt(
            _sys_prompt, _all_skills, user_id,
            conversation_id=conversation_id)

    # 5) Identity injection
    _nick = None
    try:
        from core.conversation_store import ConversationStore
        _nicks = ConversationStore.instance().get_extra(
            conversation_id, "agent_nicknames") or {}
        _nk = agent_name.lower()
        _nick = next((v for k, v in _nicks.items() if k.lower() == _nk), None)
    except Exception:
        logger.debug("exception suppressed", exc_info=True)
    from core.agent_prompt_policy import inject_common_agent_system_prompt
    _sys_prompt = inject_common_agent_system_prompt(_sys_prompt)
    if _nick:
        _sys_prompt = (
            f"[IDENTITY] Your real agent id is \"{agent_name}\". "
            f"The user has given you the nickname \"{_nick}\". "
            f"When other agents or tools refer to \"{agent_name}\" or "
            f"\"{_nick}\" (case-insensitive), they mean YOU.\n\n"
        ) + _sys_prompt
    else:
        _sys_prompt = (
            f"[IDENTITY] Your agent id is \"{agent_name}\".\n\n"
        ) + _sys_prompt

    return AgentTask(
        id=uuid.uuid4().hex[:12],
        agent_name=agent_name,
        message=message,
        system_prompt=_sys_prompt,
        model=acfg.get("model", ""),
        tools=acfg.get("tools") or None,
        max_iterations=int(acfg.get("max_iterations", 0) or 0),
        max_depth=int(acfg.get("max_depth", 0) or 0),
        timeout=int(acfg.get("timeout", 0) or 0),
        llm_service=llm_svc,
        user_id=user_id,
    )
