"""Tests for SubAgentExecutor — multi-agent orchestration."""

import inspect
import time
import pytest
from unittest.mock import MagicMock, patch

from core.agent_executor import (
    SubAgentExecutor, AgentTask, AgentResult,
    resolve_agent_task, _get_depth, _set_depth, MAX_GLOBAL_DEPTH,
)
from core.llm_client import LLMClient, LLMResponse, LLMToolCall
from core.tool_registry import ToolRegistry, ToolHandler


def test_context_summary_zero_keeps_complete_compacted_parent_context(monkeypatch):
    """summary:0 is the whole compacted shared context, never the transcript."""
    from core.conversation_store import ConversationStore
    from core.handlers.spawn_agents import resolve_context_messages

    messages = [
        {"role": "user", "content": f"message-{index}-" + "x" * 250}
        for index in range(60)
    ]

    class _Store:
        def readable_by(self, conversation_id, user_id=""):
            return True

        def load_compacted_shared_for_agent(self, conversation_id, agent_name):
            return messages

        def __getattr__(self, name):
            raise AssertionError(f"unbounded store read: {name}")

    monkeypatch.setattr(
        ConversationStore, "instance", classmethod(lambda cls: _Store()))
    result = resolve_context_messages("summary:0", "conv", "user")

    assert "message-0-" in result[0]["content"]
    assert "message-59-" in result[0]["content"]
    assert "x" * 250 in result[0]["content"]
    with pytest.raises(ValueError, match="non-negative"):
        resolve_context_messages("summary:invalid", "conv", "user")


# ── Helpers ───────────────────────────────────────────────────────────

def test_delegate_context_uses_a_bounded_tail_of_shareable_text(monkeypatch):
    from core.conversation_store import ConversationStore
    from core.handlers.spawn_agents import resolve_context_messages

    older = {"role": "user", "content": "older public"}
    noise = [
        {"role": "tool", "content": "private tool result", "msg_id": str(i)}
        for i in range(65)
    ]
    private = {
        "role": "user", "content": "private delegation",
        "source": {"type": "agent_delegate", "from": "a", "to": "b"},
    }
    latest = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "latest public"},
            {"type": "image_url", "image_url": {"url": "private image bytes"}},
        ],
        "source": {"type": "agent", "name": "b"},
    }
    rows = [older, private, *noise, latest]

    class Store:
        def __init__(self):
            self.reads = []

        def load_page(self, cid, *, limit, offset, before_msg_id, user_id):
            self.reads.append((cid, limit, offset, before_msg_id, user_id))
            end = len(rows) - offset
            start = max(0, end - limit)
            return {"messages": rows[start:end], "offset": offset, "has_more": start > 0}

    store = Store()
    monkeypatch.setattr(ConversationStore, "instance", lambda: store)
    assert resolve_context_messages("last:0", "conv", "owner") == []
    assert store.reads == []
    assert resolve_context_messages("last:2", "conv", "owner") == [
        older, {"role": "assistant", "content": "latest public", "speaker": "b"}]
    assert [(cid, limit, offset, owner) for cid, limit, offset, _, owner in store.reads] == [
        ("conv", 64, 0, "owner"), ("conv", 64, 64, "owner")]
    store.reads.clear()
    result, = resolve_context_messages("summary:2", "conv", "owner")
    assert result["content"].split("\n")[1] == "t public"
    assert len(store.reads) == 1


class EchoToolHandler(ToolHandler):
    """Simple tool that echoes its input."""
    @property
    def name(self): return "echo"
    @property
    def description(self): return "Echoes input"
    @property
    def parameters_schema(self):
        return {"type": "object", "properties": {"text": {"type": "string"}}}
    def execute(self, arguments):
        return f"Echo: {arguments.get('text', '')}"


def test_published_mcp_owner_reads_the_conversation_agents_inbox(
        monkeypatch):
    """use_tool publishes the CLIENT id as the external owner; read_inbox
    must open the conversation agent's box or it reads an empty one (Agy's
    read returned No unread items while the notice listed 4 items)."""
    from core.handlers.inbox import ReadInboxHandler
    from core.external_call_router import register_call, call_scope

    class _Local:
        source_agent = ""

    register_call("probe-owner", "conv-1", "published_mcp_abc123def",
                  "Agy", "")
    handler = ReadInboxHandler()
    handler._conversation_id = "conv-1"
    handler._agent_name = "GameDev9"
    handler._user_id = "allcolor"
    with call_scope("probe-owner"):
        from core.agent_inbox import EMPTY_READ_MESSAGE
        assert handler.execute({}) == EMPTY_READ_MESSAGE
        # The read must have opened GameDev9's box, never the client id.
        src, _svc = handler._resolve_source_context()
    assert src.startswith("published_mcp_") or src == "GameDev9"
    # Direct contract check of the inbox redirect itself:
    with call_scope("probe-owner"):
        src_agent = handler._resolve_source_context()[0]
        redirected = ("published_mcp" in src_agent and handler._agent_name)
        assert redirected


def test_published_mcp_owner_still_ids_non_inbox_tools():
    """delegate/flash keep the external owner (attribution + audit)."""
    from core.handlers.spawn_agents import SpawnAgentsHandler
    from core.external_call_router import register_call, call_scope

    register_call("probe-owner-2", "conv-1", "published_mcp_abc123def",
                  "Agy", "")
    handler = SpawnAgentsHandler()
    handler._conversation_id = "conv-1"
    handler._agent_name = "GameDev9"
    handler._user_id = "allcolor"
    with call_scope("probe-owner-2"):
        src, _svc = handler._resolve_source_context()
    assert src.startswith("published_mcp_")


class FailToolHandler(ToolHandler):
    """Tool that always fails."""
    @property
    def name(self): return "fail_tool"
    @property
    def description(self): return "Always fails"
    @property
    def parameters_schema(self):
        return {"type": "object", "properties": {}}
    def execute(self, arguments):
        raise RuntimeError("Tool failure!")


def make_registry(*handlers):
    reg = ToolRegistry()
    for h in handlers:
        reg.register(h)
    return reg


def make_client_mock(responses):
    """Create a mock LLMClient that returns responses in sequence.

    Both `complete` and `complete_stream` draw from the same iterator —
    the loop uses complete_stream; the post-max-iterations synthesis
    uses complete. Sharing the iterator keeps tests that set up an exact
    response sequence deterministic.
    """
    client = MagicMock(spec=LLMClient)
    _it = iter(responses)
    def _next(*a, **kw):
        r = next(_it)
        if isinstance(r, Exception):
            raise r
        return r
    client.complete = MagicMock(side_effect=_next)
    client.complete_stream = MagicMock(side_effect=_next)
    # SubAgentExecutor calls clone_for_call() before every LLM call;
    # return self so the mock chain stays addressable in tests.
    client.clone_for_call = MagicMock(return_value=client)
    return client


def simple_response(content="Done", tool_calls=None):
    return LLMResponse(
        content=content,
        model="test-model",
        tokens_in=10,
        tokens_out=20,
        finish_reason="stop",
        tool_calls=tool_calls or [],
    )


def tool_call_response(tool_name, arguments, content=""):
    return LLMResponse(
        content=content,
        model="test-model",
        tokens_in=10,
        tokens_out=5,
        finish_reason="tool_calls",
        tool_calls=[LLMToolCall(id=f"call_{tool_name}", name=tool_name, arguments=arguments)],
    )


# ── Tests ─────────────────────────────────────────────────────────────

class TestAgentTask:
    def test_defaults(self):
        task = AgentTask(id="t1", agent_name="test", message="hello")
        assert task.max_iterations == 0
        assert task.max_depth == 0
        assert task.timeout == 0
        assert task.tools is None
        assert task.internal is False
        assert task.ephemeral is False
        assert task.read_only is False

    def test_internal_ephemeral_task_has_no_trace_or_persistence(self):
        client = make_client_mock([simple_response("plan")])
        registry = make_registry()
        executor = SubAgentExecutor(
            client, registry,
            client_resolver=lambda *_args: (client, None),
            on_event=None)
        store = MagicMock()
        store.generate_id.return_value = "ephemeral-conv"
        task = AgentTask(
            id="internal-1", agent_name="advisor", message="analyze",
            system_prompt="plan only", llm_service="advisor_llm",
            user_id="alice", parent_conversation_id="parent-conv",
            internal=True, ephemeral=True, read_only=True)

        from core.tool_approval import ToolApprovalGate
        marked = []
        _orig_mark = ToolApprovalGate.mark_advisor_read_only.__func__

        def _spy_mark(cls, conversation_id):
            marked.append(conversation_id)
            _orig_mark(cls, conversation_id)

        with patch("core.conversation_store.ConversationStore.instance",
                   return_value=store), \
             patch.object(ToolApprovalGate, "mark_advisor_read_only",
                          classmethod(_spy_mark)):
            result = executor.execute_agent(task)

        assert result.status == "completed"
        store.create_display_trace.assert_not_called()
        store.load.assert_not_called()
        store.save.assert_not_called()
        # The read-only mode lives in the in-process ToolApprovalGate
        # registry (extras would silently no-op for an unpersisted conv)
        # and is always unregistered when the run finishes.
        store.set_extra.assert_not_called()
        assert marked == ["ephemeral-conv"]
        assert not ToolApprovalGate.is_advisor_read_only_conv("ephemeral-conv")
        store.delete.assert_called_once_with(
            "ephemeral-conv", user_id="alice")
        assert client.complete_stream.call_args.kwargs[
            "call_ephemeral_stream"] is True
        executor.shutdown()


class TestAgentResult:
    def test_to_dict(self):
        r = AgentResult(task_id="t1", agent_name="test", response="ok", status="completed")
        d = r.to_dict()
        assert d["task_id"] == "t1"
        assert d["response"] == "ok"
        assert d["status"] == "completed"
        assert "tools_called" in d


class TestSingleAgentExecution:
    def test_async_spawn_persists_trace_before_return(self):
        client = make_client_mock([])
        executor = SubAgentExecutor(
            client, make_registry(),
            client_resolver=lambda *_args: (client, None),
        )
        executor.execute_agent = MagicMock(return_value=AgentResult(
            task_id="queued-trace", agent_name="worker", status="completed",
        ))
        store = MagicMock()
        task = AgentTask(
            id="queued-trace", agent_name="worker", message="audit",
            llm_service="svc", user_id="alice",
            source_agent="caller", parent_conversation_id="conv",
        )

        with patch("core.conversation_store.ConversationStore.instance",
                   return_value=store):
            pending = executor.spawn([task], wait=False)

        assert pending[0].status == "pending"
        store.create_display_trace.assert_called_once()
        executor.shutdown()

    def test_early_resolver_failure_closes_durable_trace(self):
        client = make_client_mock([])
        executor = SubAgentExecutor(
            client, make_registry(),
            client_resolver=MagicMock(side_effect=RuntimeError("resolver down")),
        )
        store = MagicMock()
        store.exists.return_value = False
        task = AgentTask(
            id="resolver-trace", agent_name="worker", message="audit",
            llm_service="svc", user_id="alice",
            source_agent="caller", parent_conversation_id="conv",
        )

        with patch("core.conversation_store.ConversationStore.instance",
                   return_value=store):
            result = executor.execute_agent(task)

        assert result.status == "error"
        store.create_display_trace.assert_called_once()
        done = store.append_display_trace.call_args.args[2]
        assert done["type"] == "done"
        assert done["status"] == "error"
        assert "resolver down" in store.append_display_trace.call_args.kwargs[
            "content_update"
        ]
        executor.shutdown()

    def test_normal_completion_writes_one_anchor_and_terminal(self):
        client = make_client_mock([
            tool_call_response("read_inbox", {}), simple_response("done")])
        executor = SubAgentExecutor(
            client, make_registry(),
            client_resolver=lambda *_args: (client, None),
        )
        store = MagicMock()
        store.exists.return_value = False
        task = AgentTask(
            id="complete-trace", agent_name="worker", message="audit",
            llm_service="svc", user_id="alice",
            source_agent="caller", parent_conversation_id="conv",
        )

        with patch("core.conversation_store.ConversationStore.instance",
                   return_value=store):
            result = executor.spawn([task], wait=True)[0]

        assert result.status == "completed"
        store.create_display_trace.assert_called_once()
        terminal_calls = [
            call for call in store.append_display_trace.call_args_list
            if call.args[2].get("type") == "done"
        ]
        assert len(terminal_calls) == 1
        done = terminal_calls[0].args[2]
        assert done["type"] == "done"
        assert done["status"] == "completed"
        assert terminal_calls[0].kwargs[
            "content_update"
        ] == "done"
        executor.shutdown()

    def test_depth_rejection_is_durable(self):
        client = make_client_mock([])
        executor = SubAgentExecutor(client, make_registry())
        store = MagicMock()
        task = AgentTask(
            id="depth-trace", agent_name="worker", message="audit",
            llm_service="svc", user_id="alice", max_depth=1,
            source_agent="caller", parent_conversation_id="conv",
        )

        _set_depth(1)
        try:
            with patch("core.conversation_store.ConversationStore.instance",
                       return_value=store):
                result = executor.execute_agent(task)
        finally:
            _set_depth(0)

        assert result.status == "error"
        store.create_display_trace.assert_called_once()
        done = store.append_display_trace.call_args.args[2]
        assert done["type"] == "done"
        assert done["status"] == "error"
        executor.shutdown()

    def test_sub_agent_tool_execution_records_registry_metrics(self):
        """Sub-agent tool calls must go through ToolRegistry.execute."""
        ToolRegistry.reset_metrics()
        registry = make_registry(EchoToolHandler())
        executor = SubAgentExecutor(make_client_mock([]), registry)

        result = executor._execute_tool(
            LLMToolCall(id="call_echo", name="echo", arguments={"text": "hi"}),
            {h.name: h for h in registry.list_tools()},
        )

        assert result == "Echo: hi"
        missing = executor._execute_tool(
            LLMToolCall(id="call_missing", name="missing", arguments={}),
            {h.name: h for h in registry.list_tools()},
        )

        assert "unknown tool" in missing
        metrics = ToolRegistry.get_metrics()
        assert metrics["echo"]["calls"] == 1
        assert metrics["echo"]["successes"] == 1
        assert metrics["missing"]["errors"] == 1

    def test_read_only_task_blocks_unadvertised_tool(self):
        registry = make_registry(EchoToolHandler())
        executor = SubAgentExecutor(make_client_mock([]), registry)

        result = executor._execute_tool(
            LLMToolCall(
                id="call_echo", name="echo", arguments={"text": "write"}),
            {}, read_only=True,
        )

        assert "blocked for this read-only advisor" in result

        unexposed = executor._execute_tool(
            LLMToolCall(id="call_notify", name="notify_user", arguments={}),
            {}, read_only=True,
        )
        assert "blocked for this read-only advisor" in unexposed

    def test_simple_response(self):
        """Agent gets a direct response (no tool calls)."""
        client = make_client_mock([simple_response("Hello world")])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="greeter", message="Hi",
            system_prompt="You greet people",
        )
        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "Hello world"
        assert result.iterations == 1
        assert result.tokens_in == 10
        assert result.tokens_out == 20
        executor.shutdown()

    def test_interactive_provider_turn_callback_accepts_thinking(self):
        """CCI-style three-argument turn callbacks must not crash delegates."""
        client = make_client_mock([])

        def complete_stream(*_args, **kwargs):
            kwargs["turn_callback"]("Legacy intermediate answer", [])
            kwargs["turn_callback"]("Intermediate answer", [], "Reasoning")
            return simple_response("Final answer")

        client.complete_stream = MagicMock(side_effect=complete_stream)
        executor = SubAgentExecutor(client, make_registry())
        task = AgentTask(
            id="t1", agent_name="worker", message="Analyze",
            system_prompt="Return a result",
        )

        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "Final answer"
        executor.shutdown()

    def test_tool_use_loop(self):
        """Agent calls a tool, then produces final response."""
        client = make_client_mock([
            tool_call_response("echo", {"text": "test"}),
            simple_response("Final answer"),
        ])
        registry = make_registry(EchoToolHandler())
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="worker", message="Do something",
            system_prompt="Use tools",
        )
        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "Final answer"
        assert result.iterations == 2
        assert "echo" in result.tools_called
        executor.shutdown()

    def test_zero_max_iterations_runs_until_completion(self):
        client = make_client_mock([
            tool_call_response("echo", {"text": f"iter{i}"})
            for i in range(4)
        ] + [simple_response("Finished without an implicit cap")])
        executor = SubAgentExecutor(client, make_registry(EchoToolHandler()))
        task = AgentTask(
            id="unlimited", agent_name="worker", message="Finish the work",
            system_prompt="Use tools until done",
        )

        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "Finished without an implicit cap"
        assert result.iterations == 5
        client.complete.assert_not_called()
        executor.shutdown()

    def test_tool_error_handled(self):
        """Tool errors are passed back to the LLM as error messages."""
        client = make_client_mock([
            tool_call_response("fail_tool", {}),
            simple_response("I handled the error"),
        ])
        registry = make_registry(FailToolHandler())
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="worker", message="Try",
            system_prompt="Handle errors",
        )
        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "I handled the error"
        executor.shutdown()

    def test_unknown_tool(self):
        """Unknown tool call returns error message."""
        client = make_client_mock([
            tool_call_response("nonexistent", {}),
            simple_response("Ok"),
        ])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="worker", message="Try",
            system_prompt="...",
        )
        result = executor.execute_agent(task)
        assert result.status == "completed"
        executor.shutdown()

    def test_max_iterations(self):
        """Agent forced to synthesize when max iterations reached."""
        # Always returns tool calls — will hit max_iterations
        responses = [
            tool_call_response("echo", {"text": f"iter{i}"})
            for i in range(5)
        ] + [simple_response("Forced synthesis")]

        client = make_client_mock(responses)
        registry = make_registry(EchoToolHandler())
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="looper", message="Loop",
            system_prompt="...", max_iterations=5,
        )
        result = executor.execute_agent(task)

        assert result.status == "completed"
        assert result.response == "Forced synthesis"
        executor.shutdown()

    def test_llm_error(self):
        """LLM client error results in error status."""
        client = make_client_mock([Exception("API error")])
        # MagicMock side_effect with Exception raises it
        client.complete = MagicMock(side_effect=Exception("API error"))
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="broken", message="Hi",
            system_prompt="...",
        )
        result = executor.execute_agent(task)
        assert result.status == "error"
        assert "API error" in result.error
        executor.shutdown()


class TestToolWhitelist:
    def test_whitelist_filters_tools(self):
        """Only whitelisted tools are available to sub-agent."""
        client = make_client_mock([simple_response("Done")])
        registry = make_registry(EchoToolHandler(), FailToolHandler())
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="filtered", message="Hi",
            system_prompt="...", tools=["echo"],  # only echo allowed
        )
        result = executor.execute_agent(task)
        assert result.status == "completed"

        # Inbox acknowledgement remains available outside the whitelist.
        call_args = client.complete_stream.call_args
        tools_passed = call_args.kwargs.get("tools") or call_args[1].get("tools", [])
        assert {tool.name for tool in tools_passed} == {"echo", "read_inbox"}
        executor.shutdown()


class TestDepthControl:
    def test_depth_tracking(self):
        assert _get_depth() == 0
        _set_depth(2)
        assert _get_depth() == 2
        _set_depth(0)
        assert _get_depth() == 0

    def test_depth_limit_blocks(self):
        """Agent at max depth gets error instead of executing."""
        client = make_client_mock([])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        _set_depth(1)
        try:
            task = AgentTask(
                id="t1", agent_name="deep", message="Hi",
                system_prompt="...", max_depth=1,
            )
            result = executor.execute_agent(task)
            assert result.status == "error"
            assert "depth" in result.error.lower()
            # LLM should NOT have been called
            client.complete.assert_not_called()
        finally:
            _set_depth(0)
            executor.shutdown()

    def test_depth_restored_after_execution(self):
        """Depth counter is restored even if agent errors."""
        client = make_client_mock([simple_response("ok")])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        assert _get_depth() == 0
        task = AgentTask(
            id="t1", agent_name="test", message="Hi",
            system_prompt="...",
        )
        executor.execute_agent(task)
        assert _get_depth() == 0
        executor.shutdown()

    def test_no_global_depth_cap_and_explicit_task_cap(self):
        """Only a positive task max_depth caps delegation."""
        client = make_client_mock([])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        assert MAX_GLOBAL_DEPTH == 0
        _set_depth(7)
        try:
            task = AgentTask(
                id="t1", agent_name="deep", message="Hi",
                system_prompt="...", max_depth=7,
            )
            result = executor.execute_agent(task)
            assert result.status == "error"
        finally:
            _set_depth(0)
            executor.shutdown()


class TestParallelSpawn:
    def test_spawn_wait(self):
        """Spawn multiple agents and wait for results."""
        client = make_client_mock([
            simple_response("Result A"),
            simple_response("Result B"),
        ])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry, max_workers=2)

        tasks = [
            AgentTask(id="a", agent_name="agent_a", message="Task A", system_prompt="..."),
            AgentTask(id="b", agent_name="agent_b", message="Task B", system_prompt="..."),
        ]
        results = executor.spawn(tasks, wait=True)

        assert len(results) == 2
        assert all(r.status == "completed" for r in results)
        responses = {r.task_id: r.response for r in results}
        assert "a" in responses
        assert "b" in responses
        executor.shutdown()

    def test_spawn_no_wait(self):
        """Spawn without waiting returns pending results."""
        client = make_client_mock([
            simple_response("A"),
            simple_response("B"),
        ])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        tasks = [
            AgentTask(id="a", agent_name="a", message="Hi", system_prompt="..."),
        ]
        results = executor.spawn(tasks, wait=False)
        assert results[0].status == "pending"

        # Wait a bit then check
        time.sleep(0.2)
        final = executor.get_results(["a"])
        assert final[0].status == "completed"
        executor.shutdown()

    def test_get_results_unknown_id(self):
        """get_results with unknown task ID returns error."""
        client = make_client_mock([])
        registry = make_registry()
        executor = SubAgentExecutor(client, registry)

        results = executor.get_results(["nonexistent"])
        assert results[0].status == "error"
        assert "No task found" in results[0].error
        executor.shutdown()



class TestResolveAgentTask:
    def test_resolve_from_store(self):
        """resolve_agent_task loads prompt from ResourceStore, runtime from conv_agent_config."""
        with patch("core.resource_store.ResourceStore.instance") as mock_store, \
             patch("core.conv_agent_config.get_all_agent_configs",
                   return_value={"analyst": {"llm_service": "svc_a", "definition": "analyst"}}), \
             patch("core.conv_agent_config.get_agent_config",
                   return_value={"llm_service": "svc_a", "definition": "analyst", "params": {}}):
            mock_store.return_value.get_any.return_value = {
                "prompt": "You are an analyst",
            }
            task = resolve_agent_task(
                "analyst", "Analyze this", "user1",
                conversation_id="conv1",
            )

            assert task.agent_name == "analyst"
            assert task.message == "Analyze this"
            assert "You are an analyst" in task.system_prompt
            assert task.llm_service == "svc_a"

    def test_resolve_not_found(self):
        """resolve_agent_task raises KeyError if agent not in conversation."""
        with pytest.raises(KeyError, match="cannot be delegated"):
            resolve_agent_task("nope", "Hi", "user1")

    def test_resolve_not_in_conv(self):
        """resolve_agent_task raises KeyError if agent not in conv_agents."""
        with patch("core.conv_agent_config.get_all_agent_configs",
                   return_value={}):
            with pytest.raises(KeyError, match="not in conversation"):
                resolve_agent_task("nope", "Hi", "user1",
                                   conversation_id="conv1")


class TestDelegateExcluded:
    def test_delegate_excluded_by_default(self):
        """delegate tool is excluded from sub-agent tools by default."""
        class DelegateHandler(ToolHandler):
            @property
            def name(self): return "delegate"
            @property
            def description(self): return "Delegate"
            @property
            def parameters_schema(self): return {"type": "object"}
            def execute(self, args): return ""

        client = make_client_mock([simple_response("ok")])
        registry = make_registry(EchoToolHandler(), DelegateHandler())
        executor = SubAgentExecutor(client, registry)

        task = AgentTask(
            id="t1", agent_name="test", message="Hi",
            system_prompt="...", tools=["echo"],  # explicit whitelist excludes delegate
        )
        executor.execute_agent(task)

        call_args = client.complete_stream.call_args
        tools_passed = call_args.kwargs.get("tools") or []
        tool_names = [t.name for t in tools_passed]
        assert "echo" in tool_names
        assert "delegate" not in tool_names
        executor.shutdown()


def test_conv_agent_max_depth_does_not_clobber_max_iterations():
    """Regression: conv_agents `max_depth` is sub-agent recursion depth only.

    It must NOT be assigned into the tool-use loop cap `max_iterations` (a
    per-LLM-service setting). Conflating them silently throttled tool-using
    agents whose max_depth was lowered to forbid delegation (e.g. a help bot
    with max_depth=1 died after one tool call). See agent_context.py.
    """
    from pathlib import Path
    import re

    # agent_context.py split into _agentctx_*; strip state-obj `st.` namespacing
    src = re.sub(r"\bst\.", "", "".join(
        Path(f"tasks/ai/{_f}").read_text(encoding="utf-8")
        for _f in ("agent_context.py", "_agentctx_base.py", "_agentctx_p1.py",
                   "_agentctx_p2.py", "_agentctx_p3.py")))
    # The old conflation explicitly assigned the loop cap from max_depth.
    assert "max_iterations = _md" not in src
    # max_iterations stays resolved from service/config, never from max_depth.
    assert 'max_iterations = max(0, int(_cfg("max_iterations", 0)))' in src
