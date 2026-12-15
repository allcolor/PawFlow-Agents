"""Single source of truth for PawFlow agent context gauge calculation."""

from __future__ import annotations
import copy
import logging

import threading
import time
from typing import Any, Dict, Optional, Tuple


_CLI_CONTEXT_PROVIDERS = (
    "claude-code",
    "claude-code-interactive",
    "antigravity-interactive",
    "codex-app-server",
    "codex-interactive",
    "gemini",
    "acp",
    "antigravity-acp",
    "cursor-acp",
    "grok-build-acp",
    "opencode",
    "cc_mcp",
    "codex_mcp",
    "agy_mcp",
)
_USAGE_CACHE_LOCK = threading.RLock()
# Newest transcript rows read for an agent that has no stored context yet.
# A conversation transcript is NEVER read whole: the 2026-12-15 OOM came from
# this fallback materializing a 13 GB transcript for a gauge. Real agents
# always have a stored context after their first turn; this bound only
# covers a brand-new member.
_NO_CONTEXT_TAIL_ROWS = 1000
_USAGE_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
# Fallback for stores without their own extras lock (including lightweight
# test stores). Real ConversationStore writers share its per-conversation lock.
_USAGE_WRITE_LOCKS = tuple(threading.RLock() for _ in range(64))


def _context_usage_resets_measurement(usage) -> bool:
    return (usage.get("cli_context_state") == "cold"
            or usage.get("source") in {"compact_post", "compact_done", "rebuild_compact"})


def _older_context_usage(usage, current) -> bool:
    if not current:
        return False
    updated = float(usage.get("updated_at", 0) or 0)
    previous = float(current.get("updated_at", 0) or 0)
    if updated < previous:
        return True
    # Explicit context replacement can legitimately lower the gauge and reset
    # provider revisions. A late snapshot from before the reset fails above.
    if _context_usage_resets_measurement(usage):
        return False
    if current.get("context_source_measured"):
        if not usage.get("context_source_measured"):
            return True
        return (int(usage.get("context_measurement_revision", 0) or 0)
                < int(current.get("context_measurement_revision", 0) or 0))
    return False


class _ContextUsagePersistence:
    """Use at most two daemon writers for the process-wide instance.

    Each conversation/agent has one pending value and at most one reset barrier.
    Distinct pending keys have no hard global cap; active conversations drain
    serially, so different agents cannot overwrite one another's extras.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._pending = {}
        self._active = set()
        self._workers = 0
        self._threads = []
        self._stopping = False

    def submit(self, conversation_id, agent_name, usage, *, store=None):
        if not conversation_id or not agent_name or not usage or int(usage.get("max", 0) or 0) <= 0:
            return
        usage = copy.deepcopy(usage)
        key = (conversation_id, agent_name)
        with self._condition:
            if self._stopping:
                raise RuntimeError("context usage persistence has shut down")
            pending = self._pending.get(key)
            if pending and _older_context_usage(usage, pending[0]):
                return
            # Keep one reset barrier as well as the latest value: the next
            # session can restart revisions at one before the reset is written.
            reset = None
            if pending and not _context_usage_resets_measurement(usage):
                reset = pending[0] if _context_usage_resets_measurement(pending[0]) else pending[2]
            self._pending[key] = (usage, store, reset)
            if self._workers < 2 and conversation_id not in self._active:
                worker = threading.Thread(
                    target=self._drain, daemon=True, name="ctx-gauge-persist")
                self._threads = [thread for thread in self._threads if thread.is_alive()]
                self._threads.append(worker)
                self._workers += 1
                try:
                    worker.start()
                except Exception:
                    self._workers -= 1
                    raise
            self._condition.notify_all()

    def shutdown(self):
        """Drain and join workers during controlled teardown, never force-stop."""
        with self._condition:
            self._stopping = True
            threads = tuple(self._threads)
            self._condition.notify_all()
        for worker in threads:
            if worker.ident is not None:
                worker.join()

    def _drain(self):
        while True:
            with self._condition:
                # Reuse workers across heartbeat updates; retire after an idle
                # period so inactive conversations do not retain live threads.
                ready = self._condition.wait_for(
                    lambda: self._stopping or any(
                        key[0] not in self._active for key in self._pending),
                    timeout=30)
                key = next((key for key in self._pending
                            if key[0] not in self._active), None)
                if not ready or key is None:
                    self._workers -= 1
                    self._condition.notify_all()
                    return
                usage, store, reset = self._pending.pop(key)
                self._active.add(key[0])
            try:
                if reset is not None:
                    persist_context_usage(*key, reset, store=store)
                persist_context_usage(*key, usage, store=store)
            except Exception:
                logging.getLogger(__name__).debug(
                    "stream context_usage persist failed", exc_info=True)
            finally:
                with self._condition:
                    self._active.remove(key[0])
                    self._condition.notify_all()


_CONTEXT_USAGE_PERSISTENCE = _ContextUsagePersistence()


def persist_context_usage_async(conversation_id: str, agent_name: str,
                                usage: Dict[str, Any]) -> None:
    """Queue the latest gauge without waiting for storage or another writer."""
    _CONTEXT_USAGE_PERSISTENCE.submit(conversation_id, agent_name, usage)


def _agent_key(agent_name: str) -> str:
    return (agent_name or "").lower()


def _active_context(conversation_id: str, agent_name: str) -> Optional[Dict[str, Any]]:
    """Return the live PawFlow context for this conversation/agent if running."""
    if not conversation_id or not agent_name:
        return None
    try:
        from tasks.ai.agent_loop import AgentLoopTask
        inst = AgentLoopTask._live_instance
        if not inst:
            return None
        wanted = _agent_key(agent_name)
        exact_key = f"{conversation_id}:{agent_name}"
        with inst._active_contexts_lock:
            exact = inst._active_contexts.get(exact_key)
            if exact and _agent_key(exact.get("active_agent_name", "")) == wanted:
                return dict(exact)
            for key, ctx in inst._active_contexts.items():
                if not key.startswith(conversation_id + ":"):
                    continue
                if "::task::" in key:
                    continue
                if _agent_key(ctx.get("active_agent_name", "")) == wanted:
                    return dict(ctx)
            for key, ctx in inst._active_contexts.items():
                if not key.startswith(conversation_id + ":"):
                    continue
                if _agent_key(ctx.get("active_agent_name", "")) == wanted:
                    return dict(ctx)
    except Exception:
        return None
    return None


def _client_real_window(client: Any, conversation_id: str,
                        agent_name: str) -> int:
    """The provider's own context window for this stream, or 0.

    One lookup, used whether or not a turn is running. Two providers can report
    a window, and both write it per (conversation, agent):

      * ``_cli_observed_context_window_by_stream`` -- Codex, read from the
        native rollout's ``model_context_window`` (with the older TUI status
        bar derivation retained as a fallback). Checked first: it describes the
        session actually running.
      * ``_cc_context_window_by_stream`` -- Claude Code, from its own
        authoritative ``modelUsage[model].contextWindow``.

    The CC map used to be consulted only while a turn was active. Between turns
    the code reached instead for ``client._real_context_size`` /
    ``client._context_window`` -- attributes assigned NOWHERE in PawFlow, so
    that branch always resolved to 0. The denominator was therefore
    min(configured, real) during a turn and plain `configured` after it: when
    the two differ, the gauge moved at the turn boundary with nothing at all
    behind the move.
    """
    if client is None:
        return 0
    key = (conversation_id, agent_name)
    for attr in ("_cli_observed_context_window_by_stream",
                 "_cc_context_window_by_stream"):
        cw_map = getattr(client, attr, None)
        if not isinstance(cw_map, dict):
            continue
        try:
            value = max(0, int(cw_map.get(key, 0) or 0))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0


def _service_config(conversation_id: str, agent_name: str, user_id: str,
                    active_ctx: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], int, str]:
    """Return llm service config, runtime context window, and provider name."""
    if active_ctx:
        cfg = getattr(active_ctx.get("resolved_svc"), "config", None) or {}
        real = int(active_ctx.get("real_context_size") or 0)
        client = active_ctx.get("client")
        if real <= 0:
            real = _client_real_window(client, conversation_id, agent_name)
        provider = str(active_ctx.get("active_llm_provider", "")
                       or getattr(client, "provider", "") or "")
        return dict(cfg), real, provider
    try:
        from core.conv_agent_config import get_agent_config
        from core.service_registry import ServiceRegistry
        svc_id = (get_agent_config(conversation_id, agent_name).get("llm_service")
                  or "")
        if not svc_id:
            return {}, 0, ""
        registry = ServiceRegistry.get_instance()
        svc = registry.resolve(svc_id, user_id=user_id, conv_id=conversation_id)
        if svc:
            cfg = dict(getattr(svc, "config", {}) or {})
            client = svc.get_client() if hasattr(svc, "get_client") else None
            real = _client_real_window(client, conversation_id, agent_name)
            provider = str(getattr(client, "provider", "")
                           or cfg.get("provider", "") or "")
            return cfg, real, provider
        sdef = registry.resolve_definition(
            svc_id, user_id=user_id, conv_id=conversation_id)
        cfg = dict(getattr(sdef, "config", {}) or {}) if sdef else {}
        return cfg, 0, str(cfg.get("provider", "") or "")
    except Exception:
        return {}, 0, ""


def _message_identity(msg: Any) -> Tuple[str, str, str]:
    if isinstance(msg, dict):
        return (
            str(msg.get("msg_id") or msg.get("id") or ""),
            str(msg.get("role") or ""),
            str(msg.get("content") or ""),
        )
    return (
        str(getattr(msg, "msg_id", "") or getattr(msg, "id", "") or ""),
        str(getattr(msg, "role", "") or ""),
        str(getattr(msg, "content", "") or ""),
    )


def _stored_context_messages(conversation_id: str, agent_name: str,
                             store: Any) -> Any:
    ctx_data = store.load_agent_context(conversation_id, agent_name)
    if ctx_data is None:
        # Bounded tail only, read in reverse from the last segment.
        ctx_data = store.load_transcript_tail_for_agent(
            conversation_id, agent_name,
            limit=_NO_CONTEXT_TAIL_ROWS) or []
    return ctx_data or []


def _context_messages(conversation_id: str, agent_name: str, user_id: str,
                      store: Any, active_ctx: Optional[Dict[str, Any]]) -> Tuple[Any, Optional[Dict[str, Any]], bool]:
    """Return messages, cache, and whether messages are already LLMMessage objects."""
    if active_ctx:
        live_messages = active_ctx.get("messages") or []
        if active_ctx.get("_is_cli_provider"):
            # The stored messages count from the first moment, bootstrap read
            # or not. They ARE the context: a cold start does not discard them,
            # it serializes them into initial_context.md and hands the provider
            # a path. Returning [] until the provider read that file made the
            # gauge depend on a native read landing -- it showed 0% for a full
            # window, and stayed there for any provider that never reports a
            # measurement. context_usage_cache charges the messages and skips
            # the read bodies, so the same context is never counted twice.
            stored = list(_stored_context_messages(
                conversation_id, agent_name, store) or [])
            seen = {_message_identity(msg) for msg in stored}
            merged = list(stored)
            for msg in live_messages:
                ident = _message_identity(msg)
                if ident not in seen:
                    merged.append(msg)
                    seen.add(ident)
            return merged, active_ctx.get("_context_usage_cache"), False
        return live_messages, active_ctx.get("_context_usage_cache"), True
    return _stored_context_messages(conversation_id, agent_name, store), None, False


def _cli_bootstrap_tokens(active_ctx: Optional[Dict[str, Any]],
                          conversation_id: str, agent_name: str) -> int:
    if not active_ctx:
        return 0
    client = active_ctx.get("client")
    token_counts = getattr(client, "_cli_bootstrap_tokens_by_stream", None)
    if not isinstance(token_counts, dict):
        return 0
    return max(0, int(token_counts.get((conversation_id, agent_name), 0) or 0))


def _gauge_client(conversation_id: str, agent_name: str, user_id: str,
                  active_ctx: Optional[Dict[str, Any]]) -> Any:
    """Return the LLM client for this agent, active turn or not."""
    if active_ctx and active_ctx.get("client") is not None:
        return active_ctx.get("client")
    try:
        from core.conv_agent_config import get_agent_config
        from core.service_registry import ServiceRegistry
        svc_id = (get_agent_config(conversation_id, agent_name).get("llm_service")
                  or "")
        if not svc_id:
            return None
        svc = ServiceRegistry.get_instance().resolve(
            svc_id, user_id=user_id, conv_id=conversation_id)
        return svc.get_client() if hasattr(svc, "get_client") else None
    except Exception:
        return None


def _running_turn_client(conversation_id: str, agent_name: str) -> Any:
    """Return the client the live turn of this agent is running on, or None.

    ``_alc_setup`` clones the resolver's client per main loop and registers the
    clone in ``_active_claude_client``; the turn records its wire usage on that
    clone. The observation maps are shared by reference between a client and
    its OWN descendants only, so a measurement written on the turn's clone is
    invisible to the resolver's object the active context points at. Reading
    only the active context is what left GameDev7 unmeasured for a whole hour
    (2026-10-24 21:05-22:07: 246 skipped compact-checks at ~840K).
    """
    if not conversation_id or not agent_name:
        return None
    try:
        from tasks.ai.agent_loop import AgentLoopTask
        inst = AgentLoopTask._live_instance
        if not inst:
            return None
        clients = getattr(inst, "_active_claude_client", None)
        if not isinstance(clients, dict):
            return None
        return clients.get(f"{conversation_id}:{agent_name}")
    except Exception:
        return None


def _observed_context_measurement(conversation_id: str, agent_name: str,
                                  user_id: str,
                                  active_ctx: Optional[Dict[str, Any]]) -> tuple:
    """Return the prompt size the provider itself reported, or 0.

    CLI providers record their persistent session occupancy. Stateless API
    providers record the completed request's full native input usage; messages
    appended after that sample are advanced locally until the next request.

    Unlike the bootstrap counts this is read WITHOUT an active context too, so
    the gauge survives a conversation switch: the value lives on the resolved
    service client, which outlives any one turn.

    The running turn's own client is asked FIRST. A loop runs on a per-turn
    clone and records there, so asking only the active context (the resolver's
    object) reports 0 for the whole turn. A client holding nothing for this
    stream falls through instead of answering 0: a measured 0 is a real value
    that could trip a compaction.
    """
    key = (conversation_id, agent_name)
    candidates = (
        _running_turn_client(conversation_id, agent_name),
        _gauge_client(conversation_id, agent_name, user_id, active_ctx),
    )
    seen = []
    for client in candidates:
        if client is None or any(client is c for c in seen):
            continue
        seen.append(client)
        counts = getattr(client, "_cli_observed_context_tokens_by_stream", None)
        if not isinstance(counts, dict):
            continue
        tokens = max(0, int(counts.get(key, 0) or 0))
        if tokens <= 0:
            continue
        modes = getattr(client, "_observed_context_mode_by_stream", None)
        revisions = getattr(client, "_observed_context_revision_by_stream", None)
        return (
            tokens,
            str(modes.get(key, "session") if isinstance(modes, dict) else "session"),
            max(0, int(revisions.get(key, 0) or 0)) if isinstance(revisions, dict) else 0,
        )
    return 0, "", 0


def context_usage_for_messages(conversation_id: str, agent_name: str,
                               messages: Any, *, svc_cfg: Optional[Dict[str, Any]] = None,
                               real_window: int = 0, provider: str = "",
                               source: str = "context_usage",
                               cache: Optional[Dict[str, Any]] = None,
                               bootstrap_prompt_tokens: int = 0,
                               api_overhead: int = 0,
                               cli_context_state: str = "") -> Dict[str, Any]:
    """Build a context gauge from an already-loaded message list."""
    svc_cfg = dict(svc_cfg or {})
    from core.token_counter import resolve_token_multiplier
    token_multiplier = resolve_token_multiplier(svc_cfg)
    overhead = max(0, int(bootstrap_prompt_tokens or 0)) + max(0, int(api_overhead or 0))
    cache_params = cache.get("cache_params", {}) if isinstance(cache, dict) else {}
    if (overhead == 0 and str(provider) in _CLI_CONTEXT_PROVIDERS
            and cache_params.get("accounting_version") == 4):
        overhead = max(0, int(cache.get("overhead_tokens", 0) or 0))
    configured = int(svc_cfg.get("max_context_size", 0) or 0)
    from core.context_window import effective_context_window
    max_ctx = effective_context_window(configured, int(real_window or 0), fallback=0)
    if max_ctx <= 0:
        return {
            "conversation_id": conversation_id,
            "agent_name": agent_name,
            "used": 0,
            "max": 0,
            "pct": 0.0,
            "source": source,
            "updated_at": time.time(),
            "message_count": 0,
            "cache_mode": "none",
        }
    from tasks.ai.context_usage_cache import context_usage_from_cache
    usage = context_usage_from_cache(
        messages or [], max_ctx, cache, source=source,
        token_multiplier=token_multiplier,
        overhead=overhead)
    usage.update({
        "conversation_id": conversation_id,
        "agent_name": agent_name,
        "used": int(usage.get("used", 0) or 0),
        "max": int(usage.get("max", 0) or 0),
        "pct": float(usage.get("pct", 0.0) or 0.0),
    })
    if cli_context_state:
        usage["cli_context_state"] = cli_context_state
    return usage


def compute_context_usage(conversation_id: str, agent_name: str, *,
                          user_id: str = "", store: Any = None,
                          owner: Any = None, source: str = "context_usage") -> Dict[str, Any]:
    """Compute the authoritative gauge for one PawFlow agent context.

    used = size(active provider context representation)
    max = effective_context_window(configured max_context_size, provider runtime window)
    pct = used / max
    """
    if not conversation_id:
        raise ValueError("conversation_id is required")
    if not agent_name:
        raise ValueError("agent_name is required")
    if store is None:
        from core.conversation_store import ConversationStore
        store = ConversationStore.instance()

    active_ctx = _active_context(conversation_id, agent_name)
    svc_cfg, real_window, provider = _service_config(
        conversation_id, agent_name, user_id, active_ctx)
    is_cli = bool(
        (active_ctx and active_ctx.get("_is_cli_provider"))
        or provider in _CLI_CONTEXT_PROVIDERS)
    bootstrap_prompt_tokens = (
        _cli_bootstrap_tokens(active_ctx, conversation_id, agent_name)
        if is_cli else 0)
    observed_tokens, observed_mode, observed_revision = (
        _observed_context_measurement(
            conversation_id, agent_name, user_id, active_ctx))
    # API providers: the provider context PawFlow sends is messages + the
    # provider system prompt + tool definitions. The gauge must count the
    # whole thing (the injected "Context: ~x/y" note does), so the system
    # prompt and tool defs ride as overhead -- with the same token
    # multiplier as the messages, keeping every consumer on one number.
    api_overhead = 0
    if not is_cli and active_ctx is not None:
        try:
            from core.token_counter import (
                count_context_tokens, resolve_token_multiplier)
            api_overhead = count_context_tokens(
                [],
                system_prompt=str(
                    active_ctx.get("_provider_system_prompt") or ""),
                tool_defs=active_ctx.get("tool_defs"),
                multiplier=resolve_token_multiplier(svc_cfg))
        except Exception:
            api_overhead = 0
    # Codex interactive records every live session's prompt size on the
    # long-lived service client.  No active turn and no such measurement means
    # the process restarted and the old persisted snapshot describes a dead
    # TUI window.  Treat it as cold immediately so page hydration does not
    # redisplay that stale percentage until the next user turn resets it.
    cold_codex_restart = (
        provider in ("codex-interactive", "codex_mcp")
        and active_ctx is None
        and observed_tokens <= 0)
    # claude-code (-p) is the one CLI provider that measures its prompt only at
    # end-of-turn (the usage lands in CC's terminal `result` event), so for the
    # whole turn -- and the post-done flush lag -- it has no native measurement.
    # In that window the gauge would reconstruct from PawFlow's stored
    # transcript, which is NOT the provider's window: cc -p holds its own
    # rolling session and PawFlow sends a bucketed subset, so the reconstruction
    # over-counts and publishes a fake near-full percentage to three consumers
    # at once -- the UI gauge, the "Context: ~x/y" note the LLM reads, and the
    # auto-compact threshold (which can then fire a data-destroying premature
    # compaction against a window that does not exist). Treat an unmeasured
    # claude-code as cold (used=0, "measuring...") until its `result` lands; the
    # measured value then overrides. CCI and codex measure mid-turn in ~1s, so
    # they never hit this and keep their existing behaviour.
    cold_cli_unmeasured = (
        is_cli and observed_tokens <= 0 and provider == "claude-code")
    cli_context_state = ""
    if is_cli:
        if observed_tokens > 0:
            # The provider measured its own prompt. Whatever PawFlow believes
            # about session/bootstrap state, that window is demonstrably full
            # of something and the gauge is no longer an estimate.
            cli_context_state = "active"
        elif cold_codex_restart:
            cli_context_state = "cold"
        elif (active_ctx and not active_ctx.get("_cli_has_session")
                and not active_ctx.get("_cli_bootstrap_read_seen")):
            cli_context_state = (
                "bootstrap" if bootstrap_prompt_tokens > 0 else "cold")
        else:
            cli_context_state = "active"
    configured = int(svc_cfg.get("max_context_size", 0) or 0)
    if active_ctx and int(active_ctx.get("max_context_size") or 0) > 0:
        configured = int(active_ctx.get("max_context_size") or 0)

    if cold_codex_restart or cold_cli_unmeasured:
        cfg_for_count = dict(svc_cfg)
        if configured > 0:
            cfg_for_count["max_context_size"] = configured
        return context_usage_for_messages(
            conversation_id, agent_name, [], svc_cfg=cfg_for_count,
            real_window=real_window, provider=provider, source=source,
            cli_context_state="cold")

    # A CLI session the provider measured itself: the used value is that
    # measurement (see below), whatever PawFlow's messages count to. Loading
    # and re-counting the whole stored context only to discard the result ran
    # on every append -- 0.1-0.7 s of CPU per call uncontended, 1-49 s per
    # append with eight CLI agents writing at once (2026-09-29).
    measured_session = (
        is_cli and observed_tokens > 0 and observed_mode != "request")
    if measured_session:
        raw_messages, cache = [], None
    else:
        raw_messages, cache, _already_deserialized = _context_messages(
            conversation_id, agent_name, user_id, store, active_ctx)
    if cache is None and active_ctx is None and not measured_session:
        with _USAGE_CACHE_LOCK:
            cached_usage = _USAGE_CACHE.get((conversation_id, agent_name))
            if isinstance(cached_usage, dict):
                cache = dict(cached_usage)
        try:
            if cache is None:
                usage_map = store.get_extra_snapshot(conversation_id, "context_usage", {})
                if not isinstance(usage_map, dict):
                    usage_map = {}
                if not usage_map and hasattr(store, "_read_extras"):
                    raw_extras = store._read_extras(conversation_id) or {}
                    raw_usage = raw_extras.get("context_usage")
                    usage_map = raw_usage if isinstance(raw_usage, dict) else {}
                    if usage_map:
                        with _USAGE_CACHE_LOCK:
                            for aname, entry in usage_map.items():
                                if isinstance(entry, dict):
                                    _USAGE_CACHE[(conversation_id, str(aname))] = dict(entry)
                cached_usage = usage_map.get(agent_name)
                if isinstance(cached_usage, dict):
                    cache = cached_usage
        except Exception:
            logging.getLogger(__name__).debug(
                "context usage snapshot lookup failed", exc_info=True)
    if (is_cli and active_ctx is None and isinstance(cache, dict)
            and cache.get("cli_context_state") == "cold"
            and observed_tokens <= 0):
        usage = dict(cache)
        usage.update({
            "conversation_id": conversation_id,
            "agent_name": agent_name,
            "source": source,
            "updated_at": time.time(),
        })
        return usage
    messages = raw_messages or []
    cfg_for_count = dict(svc_cfg)
    if configured > 0:
        cfg_for_count["max_context_size"] = configured
    if (not is_cli and api_overhead == 0 and isinstance(cache, dict)
            and int(cache.get("overhead_tokens", 0) or 0) > 0):
        # Idle lookup with no active context: keep the last measured
        # system-prompt + tool-defs overhead so the gauge does not drop
        # when the turn ends.
        api_overhead = max(0, int(cache.get("overhead_tokens", 0) or 0))
    usage = context_usage_for_messages(
        conversation_id, agent_name, messages, svc_cfg=cfg_for_count,
        real_window=real_window, provider=provider, source=source,
        cache=cache, bootstrap_prompt_tokens=bootstrap_prompt_tokens,
        api_overhead=api_overhead,
        cli_context_state=cli_context_state)
    if observed_tokens > 0:
        # Measured beats reconstructed. Everything above counted the messages
        # PawFlow holds, which for a CLI session is a subset of the window at
        # best: it cannot see the provider's system prompt or tool schemas,
        # and cannot see a context the provider read from inside a code body
        # at all -- that case counted 0, and a gauge stuck at 0 never trips
        # auto-compaction. Keep max/cache bookkeeping, replace the number.
        max_ctx = int(usage.get("max", 0) or 0)
        usage["used"] = observed_tokens
        usage["pct"] = (observed_tokens / max_ctx) if max_ctx > 0 else 0.0
        usage["context_source_measured"] = True
        usage["context_measurement_mode"] = observed_mode
        usage["context_measurement_revision"] = observed_revision
        usage["context_measurement_tokens"] = observed_tokens
        if measured_session:
            usage["cache_mode"] = "measured"
    if active_ctx is not None:
        try:
            from tasks.ai.agent_loop import AgentLoopTask
            inst = AgentLoopTask._live_instance
            if inst:
                with inst._active_contexts_lock:
                    for key, ctx in inst._active_contexts.items():
                        if not key.startswith(conversation_id + ":"):
                            continue
                        if _agent_key(ctx.get("active_agent_name", "")) == _agent_key(agent_name):
                            ctx["_context_usage_cache"] = usage
                            break
        except Exception:
            logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
    return usage


def reset_cli_context_usage(conversation_id: str, agent_name: str, *,
                            user_id: str = "", store: Any = None,
                            source: str = "cli_context_reset") -> Optional[Dict[str, Any]]:
    """Return and install an empty gauge after CLI session invalidation."""
    active_ctx = _active_context(conversation_id, agent_name)
    svc_cfg, real_window, provider = _service_config(
        conversation_id, agent_name, user_id, active_ctx)
    if not ((active_ctx and active_ctx.get("_is_cli_provider"))
            or provider in _CLI_CONTEXT_PROVIDERS):
        return None
    key = (conversation_id, agent_name)
    active_client = active_ctx.get("client") if active_ctx else None
    gauge_client = _gauge_client(
        conversation_id, agent_name, user_id, active_ctx)
    for client in (active_client, gauge_client):
        if client is None:
            continue
        for attr in (
                "_cli_bootstrap_tokens_by_stream",
                "_cli_observed_context_tokens_by_stream",
                "_cli_observed_context_window_by_stream",
                "_cc_context_window_by_stream",
                "_observed_context_mode_by_stream",
                "_observed_context_revision_by_stream"):
            values = getattr(client, attr, None)
            if isinstance(values, dict):
                values.pop(key, None)
    # Re-resolve the service after dropping provider-native maps. Ignore every
    # runtime denominator for the cold gauge, including active_ctx's copied
    # real_context_size: all of them describe the invalidated session.
    svc_cfg, _real_window, provider = _service_config(
        conversation_id, agent_name, user_id, active_ctx)
    real_window = 0
    configured = int(svc_cfg.get("max_context_size", 0) or 0)
    if active_ctx and int(active_ctx.get("max_context_size") or 0) > 0:
        configured = int(active_ctx.get("max_context_size") or 0)
    cfg_for_count = dict(svc_cfg)
    if configured > 0:
        cfg_for_count["max_context_size"] = configured
    usage = context_usage_for_messages(
        conversation_id, agent_name, [], svc_cfg=cfg_for_count,
        real_window=real_window, provider=provider, source=source,
        cli_context_state="cold")
    try:
        from tasks.ai.agent_loop import AgentLoopTask
        inst = AgentLoopTask._live_instance
        if inst:
            with inst._active_contexts_lock:
                for key, ctx in inst._active_contexts.items():
                    if not key.startswith(conversation_id + ":"):
                        continue
                    if _agent_key(ctx.get("active_agent_name", "")) != _agent_key(agent_name):
                        continue
                    ctx["_cli_has_session"] = False
                    ctx["_cli_bootstrap_read_seen"] = False
                    ctx["_context_usage_cache"] = usage
                    ctx.pop("_auto_compact_usage_cache", None)
                    break
    except Exception:
        logging.getLogger(__name__).debug(
            "CLI context gauge reset failed", exc_info=True)
    return usage


def persist_context_usage(conversation_id: str, agent_name: str,
                          usage: Dict[str, Any], *, store: Any = None) -> None:
    if not conversation_id or not agent_name or not usage or int(usage.get("max", 0) or 0) <= 0:
        return
    if store is None:
        from core.conversation_store import ConversationStore
        store = ConversationStore.instance()
    usage = copy.deepcopy(usage)
    get_extras_lock = getattr(store, "_get_extras_lock", None)
    if callable(get_extras_lock):
        # Finish owner-index bootstrap before taking an extras lock. set_extra
        # also checks exists, but that check is then only a warm cache lookup.
        exists = getattr(store, "exists", None)
        if callable(exists) and not exists(conversation_id):
            return
        write_lock = get_extras_lock(conversation_id)
    else:
        write_lock = _USAGE_WRITE_LOCKS[hash(conversation_id) % len(_USAGE_WRITE_LOCKS)]
    with write_lock:
        usage_map = {}
        try:
            read_extras = getattr(store, "_read_extras", None)
            if callable(read_extras):
                # Cache-only snapshots may miss a patch on a cold conversation.
                snap = (read_extras(conversation_id) or {}).get("context_usage", {})
            else:
                snap = store.get_extra_snapshot(
                    conversation_id, "context_usage", {})
            if isinstance(snap, dict):
                usage_map.update({
                    str(aname): dict(entry)
                    for aname, entry in snap.items()
                    if isinstance(entry, dict)
                })
        except Exception:
            logging.getLogger(__name__).debug(
                "context usage snapshot merge failed", exc_info=True)
        with _USAGE_CACHE_LOCK:
            for (cid, aname), entry in _USAGE_CACHE.items():
                if (cid == conversation_id and isinstance(entry, dict)
                        and not _older_context_usage(entry, usage_map.get(aname))):
                    usage_map[aname] = dict(entry)
        if _older_context_usage(usage, usage_map.get(agent_name)):
            return
        usage_map[agent_name] = usage
        if hasattr(store, "set_extra"):
            store.set_extra(conversation_id, "context_usage", usage_map)
        with _USAGE_CACHE_LOCK:
            for aname, entry in usage_map.items():
                _USAGE_CACHE[(conversation_id, aname)] = dict(entry)


def usage_event_payload(usage: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "conversation_id": usage.get("conversation_id", ""),
        "agent_name": usage.get("agent_name", ""),
        "context_used": int(usage.get("used", 0) or 0),
        "context_max": int(usage.get("max", 0) or 0),
        "context_pct": float(usage.get("pct", 0.0) or 0.0),
        "context_source": usage.get("source", "context_usage"),
        "context_message_count": usage.get("message_count", 0),
        "context_cache_mode": usage.get("cache_mode", ""),
        "context_measurement_mode": usage.get("context_measurement_mode", ""),
        "context_measurement_revision": int(
            usage.get("context_measurement_revision", 0) or 0),
        "cli_context_state": usage.get("cli_context_state", ""),
        "updated_at": float(usage.get("updated_at", 0.0) or 0.0),
    }
