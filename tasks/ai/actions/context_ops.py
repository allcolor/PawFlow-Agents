"""AgentLoopTask actions — context ops"""

import logging

from tasks.ai.actions._ctxops_base import (  # noqa: F401  (re-exported helpers)
    _UNHANDLED,
    _estimate_unavailable,
    _find_cc_session_jsonl,
    _rewrite_cc_session,
    _read_jsonl_tail,
    _cc_session_entry_to_msg,
    _load_cc_session_context,
    _text_from_cli_content,
    _load_codex_session_context,
    _load_gemini_session_context,
)
from tasks.ai.actions._ctxops_k1 import _handle_ctxops_k1
from tasks.ai.actions._ctxops_k2 import _handle_ctxops_k2
from tasks.ai.actions._ctxops_k3 import _handle_ctxops_k3
from tasks.ai.actions._ctxops_k4 import _handle_ctxops_k4

from tasks.ai.actions._conv_base import _gate_conversation_action

logger = logging.getLogger(__name__)

# Every context action, and the access it needs. Same three levels as the
# conversation dispatcher:
#
# read  -- shows what the conversation holds
# write -- mutates a context, the way a collaborator working in it does
# owner -- discards history for every participant, or removes a whole context
#
# Before this table these handlers took a conversation_id and acted on it: any
# authenticated user knowing an id could read an agent context, and a read-only
# collaborator could edit or delete one.
_ACTION_ROLES = {
    # _ctxops_k1
    "view_context": "read",
    "rewind": "owner",        # restores a checkpoint over everyone's history
    "git_prune": "owner",     # drops the conversation's git history
    # _ctxops_k2. Compaction rewrites a context in place, which is what a write
    # collaborator does all day; refusing it would break shared work.
    "compact": "write",
    "rebuild": "write",
    "rebuild_full": "write",
    # _ctxops_k3
    "get_context": "read",
    "get_context_full": "read",
    "add_context_message": "write",
    "edit_context": "write",
    "replace_context": "write",
    "delete_context_message": "write",
    "delete_context_messages": "write",
    # Removing a whole context is not editing one: it destroys an agent's
    # entire memory of the conversation, for everyone.
    "delete_agent_context": "owner",
    "delete_sub_context": "owner",
    # _ctxops_k4
    "edit_message": "write",
    "delete_message": "write",
    "restart_from": "owner",  # truncates the transcript from a message on
    "get_permission_mode": "read",
    "get_tool_permissions": "read",
    # What tools may run here. A write collaborator already drives the agent,
    # so this is theirs to set; a reader must not widen it.
    "set_permission_mode": "write",
    "set_tool_permission": "write",
}

# Handled here but not scoped to an existing conversation. Empty today, and
# listed so the completeness test can tell reviewed from forgotten.
_UNSCOPED_ACTIONS = frozenset()

# Newest transcript rows shown when a view has no stored context. The
# transcript itself is never read whole (see ConversationStore).
_CTX_VIEW_TAIL_ROWS = 1000


def _handle_context_ops(self, action, body, store, user_id, flowfile, *,
                        background=True, capture_handoff=None):
    """Handle context ops actions. Returns [flowfile] or None."""
    _denied = _gate_conversation_action(_ACTION_ROLES, action, body, store,
                                        user_id, flowfile)
    if _denied is not None:
        return _denied

    def _ctx_agent_name(agent_name=""):
        """Normalize UI context selectors to store agent names."""
        return "" if agent_name in ("", "ALL", "shared") else agent_name

    def _ctx_load(conv_id, agent_name=""):
        """Load the context the agent actually sees right now.

        Same precedence as agent_loop.py at runtime: agent_context
        first (compacted/diverged view), then the compacted shared context.
        The "transcript" view and an agent without stored context show a
        bounded tail only: a conversation is never loaded whole.
        """
        if agent_name == "transcript":
            page = store.load_page(conv_id, limit=_CTX_VIEW_TAIL_ROWS,
                                   user_id=user_id) or {}
            return page.get("messages") or []
        _name = _ctx_agent_name(agent_name)
        if _name:
            ctx = store.load_agent_context(conv_id, _name)
            if ctx is not None:
                return ctx
            return store.load_transcript_tail_for_agent(
                conv_id, _name, limit=_CTX_VIEW_TAIL_ROWS) or []
        shared = store.load_context(conv_id, user_id=user_id)
        if shared is not None:
            return shared
        return store.load_shared_tail(
            conv_id, user_id=user_id, limit=_CTX_VIEW_TAIL_ROWS) or []

    def _ctx_save(conv_id, data, agent_name=""):
        """Save context for an agent (or shared if no agent)."""
        if agent_name == "transcript":
            raise ValueError(
                "Transcript is read-only here; delete transcript messages "
                "with delete_message or switch to Shared/an agent context.")
        # "shared" or "" both mean the shared context (agent="")
        _name = _ctx_agent_name(agent_name)
        store.save_agent_context(conv_id, _name, data)
        if _name:
            store.invalidate_claude_session_for_agent(conv_id, _name)
        else:
            store.invalidate_claude_sessions(conv_id)

    def _ctx_cached_usage(conv_id, agent_name=""):
        """Read persisted context gauge without recomputing the full context."""
        _name = _ctx_agent_name(agent_name)
        if not _name:
            return None
        usage_map = store.get_extra(conv_id, "context_usage", user_id=user_id) or {}
        usage = usage_map.get(_name) if isinstance(usage_map, dict) else None
        if not isinstance(usage, dict) or int(usage.get("max", 0) or 0) <= 0:
            return None
        return {
            "used": int(usage.get("used", 0) or 0),
            "max": int(usage.get("max", 0) or 0),
            "pct": float(usage.get("pct", 0.0) or 0.0),
            "source": usage.get("source", "context_usage_cache"),
            "message_count": usage.get("message_count", 0),
            "cache_mode": usage.get("cache_mode", ""),
            "updated_at": usage.get("updated_at", 0),
            "computed_from": "persisted_context_usage",
        }

    def _ctx_visible_contexts(conv_id, raw_map, selected_agent=""):
        """Return context selector entries that represent real agents/sessions."""
        if not isinstance(raw_map, dict):
            raw_map = {}
        try:
            from core.conv_agent_config import get_all_agent_configs
            active_agents = set((get_all_agent_configs(conv_id) or {}).keys())
        except Exception:
            active_agents = set()
        hidden = {"background", "notification", "system"}
        if user_id:
            hidden.add(user_id)
        try:
            owner = (store._load_cache(conv_id) or {}).get("user_id", "")
            if owner:
                hidden.add(owner)
        except Exception:
            logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
        visible = {"*": raw_map.get("*", "messages")}
        for name, status in raw_map.items():
            if not name or name == "*" or name in hidden:
                continue
            if active_agents and name not in active_agents and name != selected_agent:
                continue
            visible[name] = status
        return visible

    def _ctx_llm_service_config(conv_id, agent_name=""):
        """Return the llm_service config associated with the selected agent."""
        _name = _ctx_agent_name(agent_name)
        if not _name:
            return {}
        try:
            from core.conv_agent_config import get_agent_config
            llm_service = (get_agent_config(conv_id, _name).get("llm_service")
                           or "")
            if not llm_service:
                return {}
            from core.service_registry import ServiceRegistry
            reg = ServiceRegistry.get_instance()
            svc = reg.resolve(llm_service, user_id=user_id, conv_id=conv_id)
            if svc:
                return dict(getattr(svc, "config", {}) or {})
            sdef = reg.resolve_definition(
                llm_service, user_id=user_id, conv_id=conv_id)
            return dict(getattr(sdef, "config", {}) or {}) if sdef else {}
        except Exception:
            logger.exception(
                "Failed to resolve llm_service config for compact agent %s",
                _name)
            return {}

    def _ctx_real_context_size(conv_id, agent_name=""):
        """Return provider/CLI real context window when the client exposes it.

        Same single source as the gauge (tasks.ai.context_usage): the per-stream
        window the Claude Code stream reports. The previous lookup here read
        `_real_context_size` / `_context_window`, which PawFlow never assigns,
        so this helper always returned 0 and the cap it exists to apply was
        never applied.
        """
        _name = _ctx_agent_name(agent_name)
        if not _name:
            return 0
        try:
            from core.conv_agent_config import get_agent_config
            llm_service = (get_agent_config(conv_id, _name).get("llm_service")
                           or "")
            if not llm_service:
                return 0
            from core.service_registry import ServiceRegistry
            svc = ServiceRegistry.get_instance().resolve(
                llm_service, user_id=user_id, conv_id=conv_id)
            client = svc.get_client() if svc and hasattr(svc, "get_client") else None
            from tasks.ai.context_usage import _client_real_window
            return _client_real_window(client, conv_id, _name)
        except Exception:
            return 0

    def _ctx_max_tokens(conv_id, agent_name=""):
        """Get effective max from agent llm_service config capped by provider real window."""
        flow_default = int(self.config.get("max_context_size", 64000))
        cfg = _ctx_llm_service_config(conv_id, agent_name)
        try:
            configured = int((cfg or {}).get("max_context_size", 0) or 0)
        except Exception:
            configured = 0
        from core.context_window import effective_context_window
        return effective_context_window(
            configured, _ctx_real_context_size(conv_id, agent_name),
            fallback=flow_default)
    _helpers = (
        _ctx_agent_name, _ctx_load, _ctx_save, _ctx_cached_usage,
        _ctx_visible_contexts, _ctx_llm_service_config, _ctx_real_context_size, _ctx_max_tokens)
    for _handler in (_handle_ctxops_k1, _handle_ctxops_k2,
                     _handle_ctxops_k3, _handle_ctxops_k4):
        options = ({"background": False}
                   if _handler is _handle_ctxops_k2 and not background else {})
        if _handler is _handle_ctxops_k2 and capture_handoff is not None:
            options["capture_handoff"] = capture_handoff
        _res = _handler(self, action, body, store, user_id, flowfile, _helpers,
                        **options)
        if _res is not _UNHANDLED:
            return _res
    return None
