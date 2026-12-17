"""Hosted MCP agent providers (``hosted_*``).

A hosted MCP agent is an ``external_mcp`` agent whose MCP client (Claude Code,
Codex, Agy, OpenCode, JCode, Pi, Hermes) runs in a PawFlow-owned Docker
container instead of on the user's machine. The LLM service only selects the
client and carries its launch settings: it is never callable as an LLM.

See ``docs/HOSTED_MCP_AGENTS_PLAN.md``.
"""

from __future__ import annotations

from typing import Any, Mapping

# provider -> installer client key (scripts/install-mcp-client.py CLIENT_LABELS)
HOSTED_MCP_CLIENTS: Mapping[str, str] = {
    "hosted_cc": "cc",
    "hosted_codex": "codex",
    "hosted_agy": "agy",
    "hosted_opencode": "opencode",
    "hosted_jcode": "jcode",
    "hosted_pi": "pi",
    "hosted_hermes": "hermes",
}
HOSTED_MCP_PROVIDERS: tuple[str, ...] = tuple(HOSTED_MCP_CLIENTS)

HOSTED_MCP_NOT_CALLABLE = (
    "A hosted MCP service ({provider}) is not callable as an LLM: its agent "
    "is driven by the MCP client running in its container. Use a regular "
    "LLM service for this call (for example flash_delegate_llm_service).")


def is_hosted_mcp_provider(provider: object) -> bool:
    return str(provider or "").strip() in HOSTED_MCP_CLIENTS


def hosted_mcp_client(provider: object) -> str:
    """Installer client key of a hosted provider; ValueError otherwise."""
    key = str(provider or "").strip()
    client = HOSTED_MCP_CLIENTS.get(key)
    if not client:
        raise ValueError(f"not a hosted MCP provider: {key!r}")
    return client


def resolve_service_provider(service_id: str, *, user_id: str,
                             conversation_id: str) -> str:
    """Provider of an LLM service id, walking conv > user > global.

    Returns "" when the id does not resolve (the caller decides whether a
    missing service is an error).
    """
    if not service_id:
        return ""
    from core.service_registry import ServiceRegistry
    sdef = ServiceRegistry.get_instance().resolve_definition(
        service_id, user_id=user_id, conv_id=conversation_id)
    if sdef is None:
        return ""
    config: Any = getattr(sdef, "config", {}) or {}
    return str(config.get("provider") or "").strip()


def service_is_hosted_mcp(service_id: str, *, user_id: str,
                          conversation_id: str) -> bool:
    return is_hosted_mcp_provider(resolve_service_provider(
        service_id, user_id=user_id, conversation_id=conversation_id))
