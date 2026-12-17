"""service_flow actions for hosted MCP agents."""

import json
from types import SimpleNamespace

import pytest

from core.flowfile import FlowFile
from core.hosted_mcp_pool import HostedMcpError, HostedMcpPool
from tasks.ai.actions._sf_base import _UNHANDLED
from tasks.ai.actions._sf_hosted_mcp import _handle_sf_hosted_mcp


class FakePool:
    def __init__(self):
        self.calls = []
        self.fail_resolve = None

    def resolve_launch(self, *key):
        self.calls.append(("resolve", key))
        if self.fail_resolve:
            raise HostedMcpError(self.fail_resolve)
        return {}

    def start_async(self, *key):
        self.calls.append(("start", key))

    def stop(self, *key):
        self.calls.append(("stop", key))
        return True

    def status(self, *key):
        self.calls.append(("status", key))
        return {"state": "ready", "client": "cc"}


@pytest.fixture
def pool(monkeypatch):
    fake = FakePool()
    monkeypatch.setattr(HostedMcpPool, "instance", classmethod(lambda cls: fake))
    import core.conv_agent_config as cac
    monkeypatch.setattr(cac, "get_all_agent_configs",
                        lambda conv: {"Worker": {}})
    return fake


STORE = SimpleNamespace(resolve_owner=lambda conv: "owner")


def _call(action, body):
    flowfile = FlowFile()
    result = _handle_sf_hosted_mcp(None, action, body, STORE, "reader",
                                   flowfile, ())
    if result is _UNHANDLED:
        return None, None
    return json.loads(flowfile.content), flowfile.get_attribute(
        "http.response.status")


def test_other_actions_are_unhandled(pool):
    assert _call("open_terminal", {}) == (None, None)


def test_start_validates_then_starts_async_for_the_owner(pool):
    payload, status = _call("hosted_mcp_start", {
        "conversation_id": "c1", "agent_name": "worker"})
    assert payload == {"ok": True, "state": "starting"} and status is None
    assert pool.calls == [("resolve", ("owner", "c1", "Worker")),
                          ("start", ("owner", "c1", "Worker"))]


def test_start_with_a_non_hosted_service_is_a_conflict(pool):
    pool.fail_resolve = "not a hosted MCP service"
    payload, status = _call("hosted_mcp_start", {
        "conversation_id": "c1", "agent_name": "Worker"})
    assert status == "409" and "not a hosted" in payload["error"]
    assert [c[0] for c in pool.calls] == ["resolve"]


def test_status_and_stop(pool):
    payload, _ = _call("hosted_mcp_status", {
        "conversation_id": "c1", "agent_name": "Worker"})
    assert payload == {"ok": True, "state": "ready", "client": "cc"}
    payload, _ = _call("hosted_mcp_stop", {
        "conversation_id": "c1", "agent_name": "Worker"})
    assert payload["stopped"] is True and payload["state"] == "stopped"


def test_unknown_agent_and_missing_fields_are_rejected(pool):
    _payload, status = _call("hosted_mcp_status", {"conversation_id": "c1"})
    assert status == "400"
    _payload, status = _call("hosted_mcp_status", {
        "conversation_id": "c1", "agent_name": "ghost"})
    assert status == "400"
    assert pool.calls == []


def test_actions_are_gated_by_conversation_role():
    from tasks.ai.actions import service_flow
    assert service_flow._RELAY_ACTION_ROLES["hosted_mcp_start"] == "owner"
    assert service_flow._RELAY_ACTION_ROLES["hosted_mcp_stop"] == "owner"
    assert service_flow._RELAY_ACTION_ROLES["hosted_mcp_status"] == "read"
    assert {"hosted_mcp_start", "hosted_mcp_stop", "hosted_mcp_status"} <= (
        service_flow._CONVERSATION_REQUIRED_RELAY_ACTIONS)


def test_terminal_for_hosted_provider_uses_the_hosted_pool(monkeypatch):
    seen = []

    class Pool:
        def find_session(self, user_id, conversation_id, agent_name,
                         service_id=""):
            seen.append((user_id, conversation_id, agent_name, service_id))
            return None

    monkeypatch.setattr(HostedMcpPool, "instance",
                        classmethod(lambda cls: Pool()))
    from tasks.ai.actions._sf_k6 import _handle_sf_k6
    flowfile = FlowFile()
    _handle_sf_k6(None, "open_cc_interactive_terminal", {
        "agent_name": "Worker", "conversation_id": "c1",
        "service_id": "svc", "provider": "hosted_codex",
    }, STORE, "owner", flowfile, (None,) * 6)
    payload = json.loads(flowfile.content)
    assert "No live interactive tmux session" in payload["error"]
    assert seen == [("owner", "c1", "Worker", "svc")]
