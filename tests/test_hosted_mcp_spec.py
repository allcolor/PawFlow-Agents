"""Hosted MCP providers: mapping, LLM refusal, service schema, agent binding."""

from types import SimpleNamespace

import pytest

from core.hosted_mcp_spec import (
    HOSTED_MCP_CLIENTS,
    HOSTED_MCP_PROVIDERS,
    hosted_mcp_client,
    is_hosted_mcp_provider,
    resolve_service_provider,
)


def test_every_installer_client_has_one_hosted_provider():
    assert set(HOSTED_MCP_CLIENTS.values()) == {
        "cc", "codex", "agy", "opencode", "jcode", "pi", "hermes"}
    assert all(p.startswith("hosted_") for p in HOSTED_MCP_PROVIDERS)
    assert hosted_mcp_client("hosted_codex") == "codex"
    assert is_hosted_mcp_provider("hosted_pi")
    assert not is_hosted_mcp_provider("cc_mcp")
    with pytest.raises(ValueError):
        hosted_mcp_client("claude-code")


def test_hosted_providers_are_registered_llm_providers():
    from core.llm_client import LLMClient
    from services.llm_connection import LLMConnectionService
    for provider in HOSTED_MCP_PROVIDERS:
        assert provider in LLMClient.PROVIDERS
        assert provider in LLMConnectionService.PROVIDERS


@pytest.mark.parametrize("method", ["complete", "complete_stream"])
def test_llm_calls_on_hosted_provider_are_refused(method):
    from core.llm_client import LLMClient, LLMClientError
    client = LLMClient("hosted_cc", {})
    with pytest.raises(LLMClientError, match="not callable as an LLM"):
        getattr(client, method)([{"role": "user", "content": "hi"}])


def _service_rules():
    from services.llm_connection import LLMConnectionService
    service = object.__new__(LLMConnectionService)
    return service, service.get_parameter_rules()


def test_hosted_service_shows_only_hosted_fields():
    service, rules = _service_rules()
    hosted_rule = next(r for r in rules
                       if r["when"] == {"provider": list(HOSTED_MCP_PROVIDERS)})
    visible = {name for name, flags in hosted_rule["set"].items()
               if flags["visible"]}
    assert visible == set(service._HOSTED_MCP_FIELDS)
    assert "api_key" not in visible
    assert set(hosted_rule["set"]) == set(service.get_parameter_schema())


def test_hosted_fields_hidden_for_other_providers():
    _service, rules = _service_rules()
    other_rule = next(r for r in rules if "hosted_readonly" in r["set"]
                      and "claude-code" in r["when"].get("provider", []))
    assert "claude-code" in other_rule["when"]["provider"]
    assert not set(other_rule["when"]["provider"]) & set(HOSTED_MCP_PROVIDERS)
    assert other_rule["set"] == {
        "hosted_readonly": {"visible": False},
        "hosted_allow_exec": {"visible": False}}


class _Registry:
    def __init__(self, providers):
        self.providers = providers
        self.calls = []

    def resolve_definition(self, service_id, *, user_id="", conv_id=""):
        self.calls.append((service_id, user_id, conv_id))
        provider = self.providers.get(service_id)
        if provider is None:
            return None
        return SimpleNamespace(config={"provider": provider})


class _Store:
    def __init__(self):
        self.extra = {}

    def get_extra(self, conv_id, key):
        return self.extra.get((conv_id, key))

    def set_extra(self, conv_id, key, value):
        self.extra[(conv_id, key)] = value

    def resolve_owner(self, conv_id):
        return "alice"


@pytest.fixture
def env(monkeypatch):
    from core.conversation_store import ConversationStore
    from core.service_registry import ServiceRegistry
    registry = _Registry({"svc-hosted": "hosted_agy", "svc-llm": "openai"})
    store = _Store()
    monkeypatch.setattr(
        ServiceRegistry, "get_instance", classmethod(lambda cls: registry))
    monkeypatch.setattr(
        ConversationStore, "instance", classmethod(lambda cls: store))
    return registry, store


def test_resolve_service_provider_walks_registry(env):
    registry, _store = env
    assert resolve_service_provider(
        "svc-hosted", user_id="alice", conversation_id="c1") == "hosted_agy"
    assert resolve_service_provider(
        "missing", user_id="alice", conversation_id="c1") == ""
    assert registry.calls[0] == ("svc-hosted", "alice", "c1")


def test_binding_hosted_service_makes_agent_external_mcp(env):
    from core.conv_agent_config import get_agent_config, set_agent_config
    set_agent_config("c1", "worker", {
        "definition": "d", "runtime_kind": "llm",
        "llm_service": "svc-hosted"})
    assert get_agent_config("c1", "worker")["runtime_kind"] == "external_mcp"


def test_binding_regular_service_keeps_runtime_kind(env):
    from core.conv_agent_config import get_agent_config, set_agent_config
    set_agent_config("c1", "worker", {
        "definition": "d", "runtime_kind": "llm", "llm_service": "svc-llm"})
    assert get_agent_config("c1", "worker")["runtime_kind"] == "llm"


def test_update_without_service_change_does_not_resolve(env):
    registry, _store = env
    from core.conv_agent_config import set_agent_config
    set_agent_config("c1", "worker", {"definition": "d", "model": "x"})
    assert registry.calls == []
