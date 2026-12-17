"""Claude Code session/workdir management mixin.

Extracted from claude_code.py — handles credentials, MCP config,
session directories, and CLI command building.
"""

import json
import logging
import os
from typing import Optional

# Credential-pool CRUD, OAuth token persistence, relay-proxy URL transform, and
# the per-session workdir base live in _cc_credentials to keep this module <=800
# lines; re-exported so core.llm_providers.claude_code_session stays the public
# path and monkeypatch targets (_find_cc_service_id, _load_credentials_pool, ...)
# resolve here.
from core.llm_providers._cc_credentials import (  # noqa: F401
    _find_cc_service_id,
    _get_sessions_base,
    _load_credentials_pool,
    _maybe_transform_relay_proxy_url,
    _persist_tokens_to_service,
    _save_credentials_pool,
    _validate_oauth_token,
    add_credential_to_pool,
    recover_tokens_from_workdir,
    remove_credential_from_pool,
    reset_credentials_pool,
)

logger = logging.getLogger(__name__)


class OAuthRejectedError(Exception):
    """Anthropic explicitly rejected an OAuth refresh token.

    Raised ONLY when the token endpoint reports the refresh_token itself
    is invalid/revoked (HTTP 401/403, or 400 with an invalid_grant-class
    error). This is the only failure that means the credential is truly
    dead and may be dropped from the pool.

    Transient failures (network errors, 5xx, 429, a container killed
    mid-refresh) raise a plain RuntimeError instead and MUST NOT cost
    the user their credential — the refresh_token is still valid.
    """


class ClaudeCodeSessionMixin:
    """Session/workdir management for Claude Code CLI.

    Provides:
    - _get_session_workdir: per-conversation working directories
    - _claude_code_env: subprocess environment setup
    - _setup_credentials: OAuth token management
    - _recover_tokens: post-run token refresh recovery
    - _setup_mcp_config: MCP bridge configuration
    - _build_claude_cmd: CLI command construction
    """

    # Class-level round-robin counter
    _pool_counter = 0
    _pool_lock = __import__('threading').Lock()

    # Per-slot refresh locks: serialize concurrent refreshes of the SAME
    # pool slot across sessions in this process. Anthropic's refresh_token
    # is single-use — a successful refresh rotates it and invalidates the
    # old one. Two sessions sharing a slot (e.g. a one-credential pool, or
    # two agents resuming the same _current_pool_index) would otherwise
    # both POST the same token; the loser gets invalid_grant and wrongly
    # drops a credential the winner just renewed. Keyed by
    # (service_id, pool_index) so it is bounded by pool size.
    _refresh_locks_guard = __import__('threading').Lock()
    _refresh_locks = {}

    @classmethod
    def _slot_refresh_lock(cls, service_id: str, pool_index: int):
        """Return the process-wide lock guarding refresh of one pool slot."""
        key = (service_id, pool_index)
        with cls._refresh_locks_guard:
            lock = cls._refresh_locks.get(key)
            if lock is None:
                lock = __import__('threading').Lock()
                cls._refresh_locks[key] = lock
            return lock

    def _resolve_service_tokens(self, pool_index: int = -1,
                                user_id: str = "",
                                conversation_id: str = "") -> dict:
        """Resolve Claude tokens from the credentials pool.

        If pool_index >= 0, returns that specific credential.
        Otherwise, round-robin through the pool.

        Returns {"access_token", "refresh_token", "expires_at", "pool_index"}
        """
        import time as _t
        svc_id = getattr(self, '_agent_service', '') or ''
        uid = user_id or getattr(self, '_user_id', '') or ''
        cid = conversation_id or getattr(self, '_conversation_id', '') or ''
        pool = _load_credentials_pool(svc_id, user_id=uid, conv_id=cid)
        if not pool:
            return {"access_token": "", "refresh_token": "", "expires_at": 0, "pool_index": -1}  # nosec B105

        # Purge expired credentials (expires_at is in milliseconds)
        now_ms = int(_t.time() * 1000)
        valid = [(i, c) for i, c in enumerate(pool) if c.get("expires_at", 0) > now_ms]
        if not valid and pool:
            # All expired — try the most recent one (might still refresh)
            valid = [(len(pool) - 1, pool[-1])]

        if 0 <= pool_index < len(pool) and pool[pool_index].get("expires_at", 0) > now_ms:
            idx = pool_index
        else:
            with ClaudeCodeSessionMixin._pool_lock:
                pick = ClaudeCodeSessionMixin._pool_counter % len(valid)
                ClaudeCodeSessionMixin._pool_counter += 1
                idx = valid[pick][0]
        cred = pool[idx]
        return {
            "access_token": cred.get("access_token", ""),
            "refresh_token": cred.get("refresh_token", ""),
            "expires_at": cred.get("expires_at", 0),
            "pool_index": idx,
        }

    def _force_refresh_pool_entry(self, pool_index: int, user_id: str = "",
                                  conversation_id: str = "") -> bool:
        """Force-refresh the access_token for pool[pool_index] without
        regard to its expiry. Used on mid-stream auth failures where the
        access_token was rejected but the refresh_token may still be valid.

        If the refresh fails OR returns an invalid token, REMOVES the
        slot from the pool entirely — a credential whose refresh is
        broken is dead to us and must not be re-attempted.

        Returns True if the refresh succeeded and the pool slot was
        updated with a validated token; False otherwise.
        """
        svc_id = getattr(self, '_agent_service', '') or ''
        uid = user_id or getattr(self, '_user_id', '') or ''
        cid = conversation_id or getattr(self, '_conversation_id', '') or ''
        from services.llm_credential_oauth import credential_pool_allows_refresh
        if not credential_pool_allows_refresh(
                svc_id, user_id=uid, conv_id=cid):
            logger.info(
                "[force-refresh] PawFlow refresh disabled for pool '%s'",
                svc_id)
            return False
        pool = _load_credentials_pool(svc_id, user_id=uid, conv_id=cid)
        if pool_index < 0 or pool_index >= len(pool):
            return False
        refresh_token = pool[pool_index].get("refresh_token", "")

        def _drop_dead_slot(reason: str):
            current = _load_credentials_pool(svc_id, user_id=uid, conv_id=cid)
            if 0 <= pool_index < len(current):
                dead = current.pop(pool_index)
                _save_credentials_pool(
                    current, service_id=svc_id, user_id=uid, conv_id=cid)
                logger.warning(
                    "[force-refresh] removed dead pool[%d] (reason: %s); "
                    "remaining=%d", pool_index, reason, len(current))
                return dead
            return None

        if not refresh_token:
            _drop_dead_slot("no refresh_token")
            return False
        try:
            tokens = self._refresh_oauth_token_coordinated(
                refresh_token, service_id=svc_id, pool_index=pool_index,
                user_id=uid, conv_id=cid)
        except OAuthRejectedError as e:
            logger.warning("[force-refresh] pool[%d] refresh rejected: %s",
                           pool_index, e)
            _drop_dead_slot(f"refresh rejected: {e}")
            return False
        except Exception as e:
            # Transient failure (network / server / container kill mid
            # refresh). The refresh_token is still valid — keep the slot
            # and just fail this attempt.
            logger.warning("[force-refresh] pool[%d] transient refresh "
                           "failure, credential kept: %s", pool_index, e)
            return False
        _new_at = tokens.get("access_token", "")
        _new_rt = tokens.get("refresh_token", refresh_token)
        _new_exp = int(tokens.get("expires_at", 0) or 0)
        if not _validate_oauth_token(_new_at, _new_rt, _new_exp):
            logger.warning(
                "[force-refresh] pool[%d] returned invalid token "
                "(access_token=%r, expires_at=%r)",
                pool_index, bool(_new_at), _new_exp)
            _drop_dead_slot("refresh returned invalid token")
            return False
        # _refresh_oauth_token_coordinated already persisted these (or
        # adopted a peer's already-persisted rotation) while still holding
        # the slot lock -- do not persist again here.
        logger.info("[force-refresh] pool[%d] access_token renewed", pool_index)
        return True

    @staticmethod
    def _refresh_oauth_token(refresh_token: str, egress_proxy: str = "") -> dict:
        """Refresh OAuth token via Anthropic's platform endpoint.

        ``egress_proxy``: the service's egress proxy (docs/LLM_EGRESS_RELAY.md),
        so the refresh leaves from the same machine as the CLI traffic.

        Returns {"access_token": ..., "refresh_token": ..., "expires_at": ... (ms)}
        """
        import time
        from core.llm_egress import https_connection
        from core.llm_http_headers import pawflow_user_agent

        body = json.dumps({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
        }).encode("utf-8")

        conn = https_connection("platform.claude.com", 443,
                                egress_proxy=egress_proxy, timeout=15)
        try:
            conn.request("POST", "/v1/oauth/token", body=body, headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "User-Agent": pawflow_user_agent(),
            })
            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8")
        finally:
            conn.close()

        if resp.status != 200:
            # Distinguish a genuine grant rejection (credential is dead)
            # from a transient failure (server/network — credential is
            # still good). Only the former may drop the pool slot.
            _err = ""
            try:
                _err = str(json.loads(resp_body).get("error", "") or "")
            except Exception:
                _err = ""
            _rejected = resp.status in (401, 403) or (
                resp.status == 400 and _err in (
                    "invalid_grant", "unauthorized_client", "invalid_client"))
            if _rejected:
                raise OAuthRejectedError(
                    f"OAuth refresh rejected ({resp.status}): {resp_body[:200]}")
            raise RuntimeError(f"OAuth refresh failed ({resp.status}): {resp_body[:200]}")

        data = json.loads(resp_body)
        new_access = data.get("access_token", "")
        new_refresh = data.get("refresh_token", "")
        expires_in = data.get("expires_in", 0)
        expires_at_ms = time.time() * 1000 + expires_in * 1000

        if not new_access:
            raise RuntimeError(f"OAuth refresh returned no access_token: {resp_body[:200]}")

        return {
            "access_token": new_access,
            "refresh_token": new_refresh or refresh_token,
            "expires_at": int(expires_at_ms),
        }

    def _refresh_oauth_token_coordinated(self, refresh_token: str, *,
                                         service_id: str, pool_index: int,
                                         user_id: str, conv_id: str) -> dict:
        """Serialized, idempotent refresh of one pool slot's single-use token.

        Holds the per-slot lock for the network call AND the persist, not
        just the network call: an earlier version released the lock right
        after POSTing, before the caller persisted the new tokens. A peer
        waiting on the same lock could then acquire it, read the pool
        (still showing the OLD, now-consumed refresh_token, since the
        winner hadn't written yet), fail to detect the rotation, and
        re-POST that already-used token -- getting a genuine invalid_grant
        from Anthropic and dropping the credential, even though nothing
        was actually wrong. Persisting before releasing the lock closes
        that window: the next peer to acquire it always sees the
        already-rotated, already-persisted token.
        """
        lock = self._slot_refresh_lock(service_id, pool_index)
        with lock:
            pool = _load_credentials_pool(service_id, user_id=user_id, conv_id=conv_id)
            if 0 <= pool_index < len(pool):
                slot = pool[pool_index]
                if slot.get("access_token") and slot.get("refresh_token") != refresh_token:
                    # A peer rotated this slot while we waited for the lock;
                    # adopt its result instead of POSTing a consumed token.
                    logger.info(
                        "OAuth token [pool:%d] already refreshed by a peer "
                        "session; reusing rotated credential (no network call)",
                        pool_index)
                    return {
                        "access_token": slot.get("access_token", ""),
                        "refresh_token": slot.get("refresh_token", ""),
                        "expires_at": slot.get("expires_at", 0),
                    }
            from core.llm_egress import refresh_egress_kwargs
            tokens = self._refresh_oauth_token(
                refresh_token, **refresh_egress_kwargs(
                    service_id, user_id=user_id, conversation_id=conv_id))
            _persist_tokens_to_service(
                tokens["access_token"], tokens.get("refresh_token", refresh_token),
                int(tokens["expires_at"]), service_id=service_id,
                pool_index=pool_index, user_id=user_id, conv_id=conv_id)
            return tokens

    def _get_session_workdir(self, conversation_id: str,
                             agent_name: str = "",
                             user_id: str = "") -> str:
        """Get or create a dedicated working directory for this session.

        Path: data/claude_sessions/<user_id>/<conv_id>/<agent>/
        Falls back to data/claude_sessions/default/<conv_id>/<agent>/ if no user.
        """
        uid = user_id or getattr(self, '_user_id', '')
        if not uid:
            raise ValueError("BUG: user_id required for CC session workdir")
        cid = conversation_id
        if not cid:
            raise ValueError("BUG: conversation_id required for CC session workdir")
        if not agent_name:
            raise ValueError("BUG: agent_name required for CC session workdir")
        # Sanitize for safe paths
        uid = uid.replace(':', '_').replace('/', '_').replace('\\', '_')
        cid = cid.replace(":", "_")
        # agent_name is user-controlled (agent_create accepts any string):
        # a name like "../../x" must not escape the session root and write
        # credentials/certs into attacker-chosen directories.
        agent = (agent_name.replace('..', '_')
                 .replace(':', '_').replace('/', '_').replace('\\', '_'))
        workdir = os.path.join(_get_sessions_base(), uid, cid, agent)
        os.makedirs(workdir, exist_ok=True)
        return workdir

    def _claude_code_env(self, workdir: str = "") -> dict:
        """Build environment for claude subprocess.

        Sets CLAUDE_CONFIG_DIR to the session workdir so Claude Code
        reads credentials from our managed .credentials.json instead
        of the user's ~/.claude/.credentials.json.

        If the llm_service has api_key/base_url configured, passes them
        as ANTHROPIC_API_KEY/ANTHROPIC_BASE_URL so CC uses the API
        instead of OAuth credentials. This enables routing CC to any
        compatible endpoint (Ollama, llama.cpp, vLLM, etc.).
        """
        env = os.environ.copy()
        if workdir:
            env["CLAUDE_CONFIG_DIR"] = workdir
        # API key mode: bypass OAuth credentials entirely
        _api_key = getattr(self, 'api_key', '')
        if callable(_api_key):
            _api_key = _api_key()
        elif isinstance(_api_key, property):
            _api_key = ''
        if _api_key:
            env["ANTHROPIC_API_KEY"] = _api_key
        # Custom endpoint: route CC to any Anthropic-compatible server
        _base_url = getattr(self, 'base_url', '')
        if callable(_base_url):
            _base_url = _base_url()
        elif isinstance(_base_url, property):
            _base_url = ''
        # base_url is already transformed (relay-proxy) by LLMClient.base_url
        # property. If still a localhost URL in Docker, translate to
        # host.docker.internal so the container can reach the host.
        if _base_url:
            # CC runs inside a Docker container — any localhost / 127.0.0.1
            # URL must be translated to host.docker.internal so the
            # container can reach the host-side listener. Relay-proxy URLs
            # already point at the in-container MCP bridge; leave untouched.
            if "/relay-proxy/" not in _base_url:
                import re

                def _repl(m):
                    return m.group(1) + "host.docker.internal" + (m.group(2) or '')

                _base_url = re.sub(
                    r'(https?://)localhost(:\d+)?', _repl, _base_url)
                _base_url = re.sub(
                    r'(https?://)127\.0\.0\.1(:\d+)?', _repl, _base_url)
            env["ANTHROPIC_BASE_URL"] = _base_url
            # HTTPS relay-proxy URLs hit PawFlow via a LAN IP whose
            # self-signed cert isn't in the container's trust store.
            # Claude CLI is Node-based and honours NODE_TLS_REJECT_UNAUTHORIZED=0
            # to skip verification — safe here because the request
            # stays on the private network (private_only route) and
            # the ephemeral token is the real credential, not TLS.
            _tls_skip = (_base_url.startswith("https://")
                         and "/relay-proxy/" in _base_url)
            if _tls_skip:
                env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"
            logger.info(
                "Claude Code using custom endpoint: %s (NODE_TLS_REJECT_UNAUTHORIZED=%s)",
                _base_url, "0" if _tls_skip else "unset")
        else:
            logger.info("Claude Code no custom base_url configured")
        return env

    # Cached tool relay info (shared across all claude-code agents)
    _tool_relay_cache: Optional[tuple] = None

    @classmethod
    def _get_tool_relay_info(cls) -> tuple:
        """Get the shared tool relay service (created once, reused by all agents).

        Returns (url, token). Creates the service on first call.
        """
        try:
            from core.service_registry import ServiceRegistry, SCOPE_GLOBAL
            from services.http_listener_service import HTTPListenerService
            reg = ServiceRegistry.get_instance()

            # Main HTTP listener port — the relay registers a route on it
            # rather than binding its own dedicated port (post-refactor).
            # Without a listener running, there's nothing to register on.
            listener_instances = HTTPListenerService.all_instances()
            if not listener_instances:
                logger.error(
                    "[tool-relay] no HTTPListenerService running — "
                    "Claude Code MCP bridge cannot reach PawFlow tools "
                    "until the main listener is up.")
                return "", ""
            main_port = next(iter(listener_instances.keys()))

            # wss:// — the main listener force-redirects plain HTTP to
            # HTTPS when TLS is configured (correct behaviour), so even
            # on the internal hop we stay on TLS. Auth is handled by the
            # ephemeral pawflow_internal cookie (see core/internal_auth.py)
            # plus the tool relay's own register-step token.
            def _build_url(service_id: str) -> str:
                return f"wss://localhost:{main_port}/ws/tools/{service_id}"

            # Reuse a live tool relay from this run if present.
            for sdef in reg.resolve_by_type("toolRelay"):
                svc = reg.get_live_instance(sdef.scope, sdef.scope_id, sdef.service_id)
                if svc:
                    try:
                        # A previous lazy connect may have run before the HTTP
                        # listener existed. In that case ServiceRegistry can
                        # hold a live object whose /ws/tools route was never
                        # registered, yielding HTTP 400 on MCP bridge upgrade.
                        # Re-register before publishing the URL to a CLI.
                        svc.connect()
                    except Exception:
                        logger.debug("tool relay route refresh failed", exc_info=True)
                    if hasattr(svc, "is_connected") and not svc.is_connected():
                        logger.warning(
                            "[tool-relay] service %s exists but is not connected; "
                            "skipping cached route", sdef.service_id)
                        continue
                    cfg = getattr(sdef, "config", {}) or {}
                    token = cfg.get("token", "")
                    _sid = cfg.get("_service_id", sdef.service_id)
                    if token and _sid:
                        cls._tool_relay_cache = (_build_url(_sid), token)
                        return cls._tool_relay_cache
                # Stale from a previous run — remove it.
                try:
                    reg.uninstall(sdef.scope, sdef.scope_id, sdef.service_id)
                except Exception:
                    logging.getLogger(__name__).debug("Ignored exception", exc_info=True)

            # Create a fresh tool relay. ToolRelayService registers its
            # WS route on the main HTTPListenerService at
            # /ws/tools/{service_id} — no separate port or path.
            import uuid
            token = uuid.uuid4().hex
            service_id = "_tool_relay"
            reg.install(SCOPE_GLOBAL, "", service_id=service_id,
                        service_type="toolRelay", config={
                "token": token,
                "_service_id": service_id,
            }, description="Auto-created tool relay for Claude Code MCP bridge")
            svc = reg.get_live_instance(SCOPE_GLOBAL, "", service_id)
            if svc and (not hasattr(svc, "is_connected") or svc.is_connected()):
                logger.info(
                    "[tool-relay] registered route /ws/tools/%s on main "
                    "listener port %d",
                    service_id, main_port)
                cls._tool_relay_cache = (_build_url(service_id), token)
                return cls._tool_relay_cache
            logger.error(
                "[tool-relay] failed to register route /ws/tools/%s on main "
                "listener port %d", service_id, main_port)
        except Exception as e:
            logger.error("Failed to get/create tool relay: %s", e)
        return "", ""

    # Proactively refresh OAuth tokens that have less than this many
    # seconds of validity left, so we rarely hit mid-stream 'Not logged
    # in' failures (refresh is quick, mid-turn death is catastrophic).
    _OAUTH_REFRESH_MIN_TTL_SEC = 30 * 60

    def _setup_credentials(self, workdir: str, pool_index: int = -1,
                            exclude_indices=None, user_id: str = "",
                            conversation_id: str = ""):
        """Write .credentials.json in session workdir for Claude Code auth.

        If ANTHROPIC_API_KEY is set (via api_key config), skips OAuth
        credentials entirely — CC uses the API key directly.

        Otherwise tries credentials from the pool. When the pool permits
        PawFlow-managed refresh, a credential that is expired OR will expire
        within _OAUTH_REFRESH_MIN_TTL_SEC is refreshed proactively. When it
        does not, the credential is written unchanged so the native client can
        refresh it. exclude_indices skips pool slots that have
        already failed during the current stream (set by the retry loop
        after a mid-stream auth error).

        Only raises if NO valid credential can be obtained.
        """
        from core.llm_client import LLMClientError
        import time as _time

        # API key mode: no OAuth credentials needed
        _api_key = getattr(self, 'api_key', '')
        if callable(_api_key):
            _api_key = _api_key()
        elif isinstance(_api_key, property):
            _api_key = ''
        if _api_key:
            logger.info("Claude Code using API key (skipping OAuth credentials)")
            return

        svc_id = getattr(self, '_agent_service', '') or ''
        uid = user_id or getattr(self, '_user_id', '') or ''
        cid = conversation_id or getattr(self, '_conversation_id', '') or ''
        from services.llm_credential_oauth import credential_pool_allows_refresh
        allow_refresh = credential_pool_allows_refresh(
            svc_id, user_id=uid, conv_id=cid)
        pool = _load_credentials_pool(svc_id, user_id=uid, conv_id=cid)
        if not pool:
            raise LLMClientError(
                "Claude Code credentials not configured. "
                "Use /cls to authenticate with your Claude subscription.")

        _exclude = set(exclude_indices or ())

        # Build ordered list of indices to try
        if 0 <= pool_index < len(pool) and pool_index not in _exclude:
            indices = [pool_index] + [
                i for i in range(len(pool))
                if i != pool_index and i not in _exclude]
        else:
            # Round-robin start, then try all others
            with ClaudeCodeSessionMixin._pool_lock:
                start = ClaudeCodeSessionMixin._pool_counter % len(pool)
                ClaudeCodeSessionMixin._pool_counter += 1
            indices = [
                (start + i) % len(pool) for i in range(len(pool))
                if (start + i) % len(pool) not in _exclude]
        if not indices:
            raise LLMClientError(
                "All Claude Code credentials in the pool have already "
                "failed during this stream. Use /cls to re-authenticate.")

        dead_indices = []
        had_transient = False
        for _pidx in indices:
            cred = pool[_pidx]
            access_token = cred.get("access_token", "")
            refresh_token = cred.get("refresh_token", "")
            expires_at = cred.get("expires_at", 0)

            if not access_token:
                dead_indices.append(_pidx)
                continue

            # Proactive refresh: if the token is expired OR will expire
            # inside _OAUTH_REFRESH_MIN_TTL_SEC, refresh now so a
            # long-running agent turn doesn't hit 'Not logged in'
            # half-way through.
            if expires_at:
                _exp_s = int(expires_at) / 1000 if int(expires_at) > 1e12 else int(expires_at)
                _remaining = _exp_s - _time.time()
                if (allow_refresh
                        and _remaining < self._OAUTH_REFRESH_MIN_TTL_SEC
                        and refresh_token):
                    logger.info("OAuth token [pool:%d] %s — attempting refresh", _pidx,
                                "expired" if _remaining < 0 else f"expiring in {_remaining:.0f}s")
                    try:
                        new_tokens = self._refresh_oauth_token_coordinated(
                            refresh_token, service_id=svc_id, pool_index=_pidx,
                            user_id=uid, conv_id=cid)
                        access_token = new_tokens["access_token"]
                        refresh_token = new_tokens.get("refresh_token", refresh_token)
                        expires_at = new_tokens["expires_at"]
                        # _refresh_oauth_token_coordinated already persisted these
                        # (or adopted a peer's already-persisted rotation) while
                        # still holding the slot lock -- do not persist again here.
                        pool[_pidx]["access_token"] = access_token
                        pool[_pidx]["refresh_token"] = refresh_token
                        pool[_pidx]["expires_at"] = int(expires_at)
                        logger.info("OAuth token [pool:%d] refreshed — expires in %.1fh",
                                    _pidx, (int(expires_at)/1000 - _time.time()) / 3600)
                    except OAuthRejectedError as e:
                        logger.warning("OAuth token [pool:%d] rejected, removing: %s",
                                       _pidx, e)
                        dead_indices.append(_pidx)
                        continue
                    except Exception as e:
                        # Transient refresh failure — the credential is
                        # NOT dead and must stay in the pool.
                        had_transient = True
                        if _remaining < 0:
                            # Already expired and we couldn't refresh
                            # now: unusable this turn, but keep it.
                            logger.warning(
                                "OAuth token [pool:%d] expired; refresh "
                                "temporarily failed, credential kept: %s",
                                _pidx, e)
                            continue
                        # Not expired yet — keep using the current
                        # access_token (still valid for a while).
                        logger.warning(
                            "OAuth token [pool:%d] proactive refresh "
                            "temporarily failed, using current token: %s",
                            _pidx, e)
                elif allow_refresh and _remaining < 0 and not refresh_token:
                    logger.warning("OAuth token [pool:%d] expired, no refresh token", _pidx)
                    dead_indices.append(_pidx)
                    continue

            # This credential works — use it
            self._current_pool_index = _pidx - sum(
                1 for _dead_idx in dead_indices if _dead_idx < _pidx)

            # Clean up dead credentials
            if dead_indices:
                pool = [c for i, c in enumerate(pool) if i not in dead_indices]
                _save_credentials_pool(
                    pool, service_id=svc_id, user_id=uid, conv_id=cid)
                logger.info("Removed %d dead credential(s) from pool, %d remaining",
                            len(dead_indices), len(pool))
            break
        else:
            # All credentials failed. Only genuinely-dead slots are
            # dropped; slots that failed transiently stay in the pool.
            if dead_indices:
                pool = [c for i, c in enumerate(pool) if i not in dead_indices]
                _save_credentials_pool(
                    pool, service_id=svc_id, user_id=uid, conv_id=cid)
            if had_transient:
                raise LLMClientError(
                    "Claude Code OAuth refresh is temporarily unavailable "
                    "(network/server error). Your saved credentials are "
                    "intact — retry in a moment.")
            raise LLMClientError(
                "All Claude Code credentials expired and refresh failed. "
                "Use /cls to re-authenticate.")

        creds = {
            "claudeAiOauth": {
                "accessToken": access_token,
                "refreshToken": refresh_token,
                "expiresAt": int(expires_at),
                "scopes": [
                    "org:create_api_key",
                    "user:profile",
                    "user:inference",
                    "user:sessions:claude_code",
                    "user:mcp_servers",
                    "user:file_upload",
                ],
            }
        }
        creds_path = os.path.join(workdir, ".credentials.json")
        with open(creds_path, "w", encoding="utf-8") as f:
            json.dump(creds, f)

    def _recover_tokens(self, workdir: str, user_id: str = "",
                        conversation_id: str = ""):
        """Read back tokens from workdir after a run.

        Claude Code may have refreshed the access_token during the run.
        If tokens changed, update the correct pool slot.
        """
        creds_path = os.path.join(workdir, ".credentials.json")
        if not os.path.exists(creds_path):
            return
        try:
            with open(creds_path, "r", encoding="utf-8") as f:
                creds = json.load(f)
            oauth = creds.get("claudeAiOauth", {})
            new_access = oauth.get("accessToken", "")
            new_refresh = oauth.get("refreshToken", "")
            new_expires = oauth.get("expiresAt", 0)
            if not new_access:
                return

            _pidx = getattr(self, '_current_pool_index', -1)
            _current = self._resolve_service_tokens(
                pool_index=_pidx, user_id=user_id,
                conversation_id=conversation_id)
            if new_access == _current.get("access_token", ""):
                return

            _service_id = getattr(self, '_agent_service', '') or ''
            _persist_tokens_to_service(
                new_access, new_refresh, new_expires,
                service_id=_service_id, pool_index=_pidx,
                user_id=user_id, conv_id=conversation_id)
            logger.info("Recovered refreshed tokens [pool:%d] for '%s'", _pidx, _service_id)
        except Exception as e:
            logger.debug("Token recovery failed: %s", e)

    def _setup_mcp_config(self, workdir: str, user_id: str = "",
                          conversation_id: str = "",
                          agent_name: str = "") -> tuple:
        """Write MCP config to workdir.

        Returns (mcp_path, internal_token). The caller owns the lifecycle of
        ``internal_token`` and MUST pass it to ``core.internal_auth.revoke_token``
        once the CC invocation ends (success or failure), otherwise the token
        lingers valid in memory until server restart.
        """
        # CC runs inside a Docker container — the MCP bridge script is
        # bind-mounted at /opt/pawflow/mcp_bridge.py (see pool._spawn_container).
        mcp_bridge = "/opt/pawflow/mcp_bridge.py"
        python_bin = "python3"

        relay_url, relay_token = self._get_tool_relay_info()
        if not relay_url:
            logger.warning("No toolRelay service — MCP bridge will have no tools")

        # Replace localhost with the host IP reachable from the container.
        if relay_url:
            from core.docker_utils import get_host_ip
            _host_ip = get_host_ip()
            relay_url = relay_url.replace("localhost", _host_ip)
            relay_url = relay_url.replace("127.0.0.1", _host_ip)

        # Server-spawned CC container has no user session cookies. Mint a
        # fresh internal-auth token scoped to this call: the MCP bridge
        # sends it in the WS upgrade Cookie, and the listener bypasses the
        # private-gateway + session checks for /ws/tools/* on valid tokens.
        # Regenerated on every spawn/config write, TTL-bound, in-memory only.
        from core.internal_auth import mint_token
        internal_token = mint_token()

        config = {
            "mcpServers": {
                "pawflow": {
                    "command": python_bin,
                    "args": [mcp_bridge],
                    "env": {
                        "PAWFLOW_TOOL_RELAY_URL": relay_url,
                        "PAWFLOW_TOOL_RELAY_TOKEN": relay_token,
                        "PAWFLOW_INTERNAL_TOKEN": internal_token,
                        "PAWFLOW_USER_ID": user_id or "",
                        "PAWFLOW_CONVERSATION_ID": conversation_id or "",
                        "PAWFLOW_AGENT_NAME": agent_name or "",
                    },
                }
            }
        }

        mcp_path = os.path.join(workdir, ".mcp.json")
        with open(mcp_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

        self._cc_write_plugin_settings(workdir)

        logger.info("MCP config written: %s (relay=%s)", mcp_path, relay_url)
        return mcp_path, internal_token

    def _cc_write_plugin_settings(self, workdir: str) -> None:
        """Merge native Claude Code plugin config into
        <workdir>/.claude/settings.json.

        `claude_plugins` (llmConnection param): comma-separated plugin ids,
        normally qualified as `plugin@marketplace` — each becomes
        settings["enabledPlugins"][id] = true. `claude_marketplaces`:
        comma-separated `name=owner/repo` (github source) or
        `name=<git-url>` (git source) — each becomes an
        settings["extraKnownMarketplaces"] entry. Claude Code auto-installs
        known marketplaces and enabled plugins on startup.

        Merge-based writer: reads the existing settings.json and only
        touches the two plugin keys, so the CCI pool's hook/permission
        settings written to the same file are preserved (and vice versa —
        the pool writer is also merge-based). No plugins configured and no
        stale keys present = no file touched.
        """
        cfg = getattr(self, "config", None) or {}
        try:
            plugins_raw = str(cfg.get("claude_plugins", "") or "")
            markets_raw = str(cfg.get("claude_marketplaces", "") or "")
        except Exception:
            return
        plugins = [p.strip() for p in plugins_raw.split(",") if p.strip()]
        marketplaces = {}
        for part in markets_raw.split(","):
            name, sep, source = part.strip().partition("=")
            name = name.strip()
            source = source.strip()
            if not name or not sep or not source:
                continue
            if "://" in source:
                marketplaces[name] = {"source": {"source": "git",
                                                 "url": source}}
            else:
                marketplaces[name] = {"source": {"source": "github",
                                                 "repo": source}}
        settings_path = os.path.join(workdir, ".claude", "settings.json")
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
            if not isinstance(settings, dict):
                settings = {}
        except (FileNotFoundError, json.JSONDecodeError):
            settings = {}
        had_keys = ("enabledPlugins" in settings
                    or "extraKnownMarketplaces" in settings)
        if not plugins and not marketplaces and not had_keys:
            return
        # Full ownership of the two keys: removed config entries disable
        # the plugin on the next session instead of lingering forever.
        settings.pop("enabledPlugins", None)
        settings.pop("extraKnownMarketplaces", None)
        if plugins:
            settings["enabledPlugins"] = {p: True for p in plugins}
        if marketplaces:
            settings["extraKnownMarketplaces"] = marketplaces
        os.makedirs(os.path.dirname(settings_path), exist_ok=True)
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
            f.write("\n")
        logger.info("[cc] plugin settings merged: %s (plugins=%d, "
                    "marketplaces=%d)", settings_path, len(plugins),
                    len(marketplaces))

    # All built-in Claude Code tools that must be disabled
    # (server filesystem != user's filesystem — everything goes through MCP).
    # Monitor is included because its stdout-log file lives on the agent
    # sandbox (/tmp/claude-*/tasks/*.output) and is invisible to the
    # relay-mediated MCP tools; use mcp__pawflow__use_tool(bash,
    # run_in_background=true) for long-running commands instead.
    # ScheduleWakeup and PushNotification are replaced by pawflow-native
    # MCP tools of the same name (see core.handlers.file_ops and
    # core.handlers.push_notification). The built-ins are blocked so the
    # agent never falls through — it calls mcp__pawflow__use_tool(
    # ScheduleWakeup, ...) / (PushNotification, ...) instead.
        # Native file-IO tools (Read/Edit/Write/Glob/Grep/NotebookEdit) are
    # deliberately ALLOWED (mirrors the codex provider): the agent must read its
    # local PawFlow bootstrap (/cc_sessions/.../initial_context.md) and session
    # files even when no relay is connected. Bash stays blocked because the
    # container shell sees the wrong cwd (not the relay /workspace); the rest
    # shadow a PawFlow MCP equivalent. Steering to MCP is via the prompt.
    _DISALLOWED_BUILTIN_TOOLS = (
        "Bash,WebFetch,WebSearch,"
        "Task,Agent,ToolSearch,ListMcpResourcesTool,ReadMcpResourceTool,"
        "EnterPlanMode,ExitPlanMode,EnterWorktree,ExitWorktree,"
        "RemoteTrigger,Skill,TaskOutput,TaskStop,TodoWrite,"
        "CronCreate,CronDelete,CronList,Monitor,"
        "ScheduleWakeup,PushNotification"
    )

    def _build_claude_cmd(self, model: str,
                          session_id: str = "",
                          mcp_config_path: str = "",
                          workdir: str = "") -> list:
        """Build claude CLI command with bidirectional stream-json.

        --disallowedTools: blocks ALL built-in tools (filesystem is remote)
        --strict-mcp-config: ignores pre-existing MCP configs
        Only our pawflow MCP tools (get_tool_schema, use_tool) remain.
        If MCP fails, Claude Code has ZERO tools and stops.

        CC always runs inside a pool-managed Docker container (1 CC per
        container); `_pool_popen` injects docker exec and the setsid /
        unshare wrapper around this arg list.
        """
        claude_args = ["-p"]
        if session_id:
            claude_args.extend(["--resume", session_id])
        claude_args.extend([
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--include-partial-messages",
            # Anthropic SDK _configure_can_use_tool uses this stdio route;
            # --permission-prompts host selects policy, not the transport.
            "--permission-prompt-tool", "stdio",
        ])
        model = (model or "").strip()
        if model:
            claude_args.extend(["--model", model])
        claude_args.extend([
            "--dangerously-skip-permissions",
            "--max-turns", "1000",
            "--verbose",
            "--thinking-display", "summarized",
            "--strict-mcp-config",
        ])
        _effort = self._cfg("effort", "")
        if _effort:
            claude_args.extend(["--effort", _effort])
        if mcp_config_path:
            claude_args.extend(["--mcp-config", mcp_config_path])
        # disallowedTools LAST — variadic option, must not consume other flags
        claude_args.extend(["--disallowedTools", self._DISALLOWED_BUILTIN_TOOLS])

        # Container is acquired and exec'd by the caller via _pool_popen /
        # pool.exec_claude; we just return the CLI args.
        self._pool_claude_args = claude_args
        return claude_args
