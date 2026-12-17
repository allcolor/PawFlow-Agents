"""service_flow actions for hosted MCP agents (core/hosted_mcp_pool.py).

``hosted_mcp_start`` / ``hosted_mcp_stop`` (conversation owner) and
``hosted_mcp_status`` (readers). Start never blocks the HTTP worker: it
returns ``starting`` and the UI polls status.
"""

import json
import logging

from tasks.ai.actions._sf_base import _UNHANDLED

logger = logging.getLogger(__name__)

HOSTED_MCP_ACTIONS = frozenset({
    "hosted_mcp_start", "hosted_mcp_stop", "hosted_mcp_status"})


def _reply(flowfile, payload, status=200):
    flowfile.set_content(json.dumps(payload).encode())
    if status != 200:
        flowfile.set_attribute("http.response.status", str(status))
    return [flowfile]


def _handle_sf_hosted_mcp(self, action, body, store, user_id, flowfile,
                          _helpers):
    """Returns a response or _UNHANDLED."""
    if action not in HOSTED_MCP_ACTIONS:
        return _UNHANDLED
    conversation_id = str(
        body.get("conversation_id", "")
        or flowfile.get_attribute("http.conversation_id") or "").strip()
    agent_name = str(body.get("agent_name", "") or "").strip()
    if not conversation_id or not agent_name:
        return _reply(flowfile, {
            "error": "conversation_id and agent_name are required"}, 400)
    from core.conv_agent_config import get_all_agent_configs
    configs = get_all_agent_configs(conversation_id) or {}
    canonical = next((name for name in configs if isinstance(name, str)
                      and name.lower() == agent_name.lower()), "")
    if not canonical:
        return _reply(flowfile, {
            "error": "agent_name must identify an agent of this conversation"
        }, 400)
    from core.hosted_mcp_pool import HostedMcpError, HostedMcpPool
    pool = HostedMcpPool.instance()
    # Sessions are owned by the conversation owner, whoever reads them.
    owner = str(store.resolve_owner(conversation_id) or user_id)
    try:
        if action == "hosted_mcp_start":
            # Validate synchronously so a wrong service fails the request.
            pool.resolve_launch(owner, conversation_id, canonical)
            pool.start_async(owner, conversation_id, canonical)
            return _reply(flowfile, {"ok": True, "state": "starting"})
        if action == "hosted_mcp_stop":
            stopped = pool.stop(owner, conversation_id, canonical)
            return _reply(flowfile, {"ok": True, "stopped": stopped,
                                     "state": "stopped"})
        return _reply(flowfile, {
            "ok": True, **pool.status(owner, conversation_id, canonical)})
    except HostedMcpError as exc:
        return _reply(flowfile, {"error": str(exc)}, 409)
    except Exception as exc:
        logger.warning("[hosted-mcp] %s failed", action, exc_info=True)
        return _reply(flowfile, {"error": str(exc)}, 500)
