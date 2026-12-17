"""Antigravity CLI interactive sessions.

This pool starts the real ``agy`` CLI in tmux with Gemini OAuth/MCP config and
a transparent observer proxy for ``daily-cloudcode-pa.googleapis.com``. The
same tmux/proxy foundation is used by both the diagnostics observer action and
the ``antigravity-interactive`` LLM provider.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import socket
import subprocess  # nosec B404 - Docker/tmux process control is this module's job.
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import core.paths as _paths
from core._cci_pool_spawn import (
    OBSERVATION_HOOK_TIMEOUT_SECONDS,
    _InteractiveContainerSpawnMixin as _CciSpawn,
)
from core.apparmor import apparmor_security_opts
from core.cc_interactive_certs import ca_private_key_is_host_only, generate_leaf
from core.docker_utils import (
    docker_cmd,
    get_server_id,
    pawflow_container_labels,
    to_host_path,
    translate_path,
)
from core.managed_mcp_spec import (
    MANAGED_MCP_LAUNCH_REVISION,
    MANAGED_MCP_OBSERVATION_MODE,
    MITM_OBSERVATION_MODE,
    managed_mcp_observation_mode,
    managed_mcp_spec,
)

if TYPE_CHECKING:
    from core.llm_client import LLMClient


logger = logging.getLogger(__name__)


def _docker(cmd, **kwargs):
    """``subprocess.run(cmd)`` for a docker command, on the relay host when
    the container it names was started there (core/cli_runtime/registry)."""
    from core.cli_runtime.registry import docker_run
    prefix = docker_cmd()
    return docker_run(
        list(cmd[len(prefix):]),
        lambda args, **kw: subprocess.run(prefix + args, **kw),  # nosec B603
        **kwargs)


from core._antigravity_base import (  # noqa: F401,E402
    ANTIGRAVITY_BACKEND_HOST,
    AntigravityObserverSession,
)
from core._antigravity_input import _AntigravityInputMixin  # noqa: E402
from core._antigravity_manual import _AntigravityManualIngestMixin  # noqa: E402


class AntigravityObserverPool(_AntigravityManualIngestMixin, _AntigravityInputMixin):
    """Persistent observer containers keyed by user/conversation/agent/service."""

    _instance: Optional["AntigravityObserverPool"] = None
    _instance_lock = threading.Lock()
    _TMUX_TARGET = "pawflow-agy:0.0"
    _LITERAL_CHUNK_BYTES = 512
    _LITERAL_CHUNK_DELAY_SECONDS = 0.2
    _NO_DONE_IDLE_DRAIN_SECONDS = 8.0

    @classmethod
    def instance(cls) -> "AntigravityObserverPool":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str, str, str], AntigravityObserverSession] = {}
        # Run the in-container CLI as the host launcher's uid/gid
        # (PAWFLOW_RUN_UID/GID) — the uid that owns the cc_sessions slot — never
        # a hardcoded 1000, which lands in the wrong /tmp/tmux-<uid>/ and hits
        # EACCES on deployments launched under a different uid (e.g. 1001).
        # Same contract as every other provider pool (CCI/codex/gemini).
        self.run_uid = self._numeric_env("PAWFLOW_RUN_UID", "1000")
        self.run_gid = self._numeric_env("PAWFLOW_RUN_GID", "1000")

    @staticmethod
    def _numeric_env(name: str, default: str) -> str:
        value = os.environ.get(name, default).strip()
        return value if value.isdigit() else default

    def _user_spec(self) -> str:
        """`<uid>:<gid>` for `docker exec --user`, mapped to the host launcher."""
        return f"{self.run_uid}:{self.run_gid}"

    @staticmethod
    def _safe(value: str) -> str:
        return (value or "").replace(":", "_").replace("/", "_").replace("\\", "_")

    @staticmethod
    def _base_dir() -> Path:
        return _paths.RUNTIME_DIR / "sessions" / "antigravity-observer"

    @classmethod
    def _workdir(cls, user_id: str, conversation_id: str, agent_name: str) -> str:
        if not user_id:
            raise ValueError("user_id is required for Antigravity observer")
        if not conversation_id:
            raise ValueError("conversation_id is required for Antigravity observer")
        if not agent_name:
            raise ValueError("agent_name is required for Antigravity observer")
        path = cls._base_dir() / cls._safe(user_id) / cls._safe(conversation_id) / agent_name
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    @staticmethod
    def _physical_container_workdir(user_id: str, conversation_id: str, agent_name: str) -> str:
        return "/cc_sessions_host/{}/{}/{}".format(
            AntigravityObserverPool._safe(user_id),
            AntigravityObserverPool._safe(conversation_id),
            agent_name,
        )

    @staticmethod
    def _container_workdir(user_id: str, conversation_id: str, agent_name: str) -> str:
        return "/cc_sessions/{}/{}".format(
            AntigravityObserverPool._safe(conversation_id),
            agent_name,
        )

    def start(self, *, user_id: str, conversation_id: str, agent_name: str,
              service_id: str = "", model: str = "") -> AntigravityObserverSession:
        key = (user_id, conversation_id, agent_name, service_id or "")
        stale = None
        with self._lock:
            existing = self._sessions.get(key)
            if existing and self._is_usable(existing):
                existing.last_used = time.time()
                self._ensure_manual_ingest(existing)
                return existing
            if existing:
                self._sessions.pop(key, None)
                stale = existing
        if stale:
            logger.info("Restarting stale Antigravity observer session %s", stale.name)
            self.kill(stale)
        state = self._start_new(user_id, conversation_id, agent_name, service_id or "", model or "")
        self._ensure_manual_ingest(state)
        with self._lock:
            self._sessions[key] = state
        return state

    def ensure_started(self, client, model: str, user_id: str,
                       conversation_id: str, agent_name: str,
                       before_launch=None) -> AntigravityObserverSession:
        """Return the live session for this key, launching one if there is none.

        ``before_launch`` is called at the instant this becomes a LAUNCH and
        not a reuse, and may refuse it by raising -- see
        ``_cli_require_cold_context``. It is never called on the reuse path.
        A refusal still destroys the unusable session: it has already left the
        registry by then, and a container nobody tracks is a container nobody
        kills -- the cold retry would launch a second one beside it. The kill
        is in a ``finally`` for that reason.
        """
        service_id = getattr(client, "_agent_service", "") or ""
        key = (user_id, conversation_id, agent_name, service_id)
        stale = None
        with self._lock:
            existing = self._sessions.get(key)
            if (existing and self._is_usable(existing)
                    and self._session_compatible(existing, client)):
                existing.last_used = time.time()
                return existing
            if existing:
                self._sessions.pop(key, None)
                stale = existing
        try:
            if before_launch is not None:
                before_launch()
        finally:
            if stale:
                logger.info("Restarting stale Antigravity interactive session %s", stale.name)
                self.kill(stale)
        state = self._start_new(
            user_id, conversation_id, agent_name, service_id, model or "",
            client=client)
        with self._lock:
            self._sessions[key] = state
        return state

    def find_session(self, user_id: str, conversation_id: str, agent_name: str,
                     service_id: str = "") -> Optional[AntigravityObserverSession]:
        key = (user_id, conversation_id, agent_name, service_id or "")
        with self._lock:
            state = self._sessions.get(key)
            if state and self._is_alive(state.name):
                state.last_used = time.time()
                return state
            if state:
                self._sessions.pop(key, None)
        return None

    def find_by_session_token(
            self, session_token: str) -> Optional[AntigravityObserverSession]:
        """Return the managed session registered under ``session_token``."""
        if not session_token:
            return None
        with self._lock:
            for state in self._sessions.values():
                if state.session_token == session_token:
                    return state
        return None

    def list_sessions(self, user_id: str, conversation_id: str, service_id: str = "") -> list[dict]:
        now = time.time()
        out = []
        with self._lock:
            for key, state in list(self._sessions.items()):
                uid, conv, agent, svc = key
                if uid != user_id or conv != conversation_id:
                    continue
                if service_id and svc != service_id:
                    continue
                alive = self._is_alive(state.name)
                if not alive:
                    self._sessions.pop(key, None)
                    continue
                out.append({
                    "user_id": uid,
                    "conv_id": conv,
                    "agent_name": agent,
                    "service_id": svc,
                    "container_name": state.name,
                    "log_path": state.log_path,
                    "idle_seconds": max(0.0, now - state.last_used),
                    "lived_seconds": max(0.0, now - state.created_at),
                    "provider": (
                        getattr(state, "provider", "")
                        if getattr(state, "observation_mode", "")
                        == MANAGED_MCP_OBSERVATION_MODE
                        else "antigravity-observer"),
                    "observation_mode": getattr(
                        state, "observation_mode", MITM_OBSERVATION_MODE),
                })
        return out

    def kill_and_evict_by_session_token(self, session_token: str, reason: str) -> int:
        """Retire only this native session, preserving any replacement."""
        if not session_token:
            return 0
        with self._lock:
            victims = [(key, state) for key, state in self._sessions.items()
                       if state.session_token == session_token]
            for key, _state in victims:
                self._sessions.pop(key, None)
        for _key, state in victims:
            logger.info("[ag-live] kill_by_session_token %s (%s)", state.name, reason)
            self.kill(state)
        return len(victims)

    def kill_and_evict_by_conv(self, conv_id: str, reason: str) -> int:
        """Kill all live Antigravity sessions for one conversation."""
        with self._lock:
            victims = [(key, state) for key, state in self._sessions.items()
                       if key[1] == conv_id]
            for key, _state in victims:
                self._sessions.pop(key, None)
        for key, state in victims:
            logger.info("[ag-live] kill_by_conv %s/%s/%s (%s)",
                        key[1][:8], key[2], key[3], reason)
            self.kill(state)
        return len(victims)

    def kill_and_evict_by_conv_agent(self, conv_id: str, agent_name: str,
                                      reason: str) -> int:
        """Kill live Antigravity sessions for one (conversation, agent) pair."""
        with self._lock:
            victims = [(key, state) for key, state in self._sessions.items()
                       if key[1] == conv_id and key[2] == agent_name]
            for key, _state in victims:
                self._sessions.pop(key, None)
        for key, state in victims:
            logger.info("[ag-live] kill_by_conv_agent %s/%s/%s (%s)",
                        key[1][:8], key[2], key[3], reason)
            self.kill(state)
        return len(victims)

    def touch(self, state: AntigravityObserverSession) -> None:
        with self._lock:
            state.last_used = time.time()

    def begin_turn(self, state: AntigravityObserverSession) -> None:
        """Mark a managed turn as running so it cannot be treated as idle."""
        with self._lock:
            state.in_flight += 1
            state.last_used = time.time()

    def end_turn(self, state: AntigravityObserverSession) -> None:
        """Release a managed turn and clear its duplicate-submit guard."""
        self.mark_submit_complete(state)
        with self._lock:
            state.in_flight = max(0, state.in_flight - 1)
            state.last_used = time.time()

    @staticmethod
    def _client_provider(client) -> str:
        value = getattr(client, "provider", "")
        return value if isinstance(value, str) else ""

    @classmethod
    def _observation_mode_for(cls, client) -> str:
        return managed_mcp_observation_mode(cls._client_provider(client))

    @classmethod
    def _session_compatible(cls, state: AntigravityObserverSession,
                            client) -> bool:
        provider = cls._client_provider(client)
        if not provider:
            return True
        wanted_mode = managed_mcp_observation_mode(provider)
        if getattr(state, "egress", "") != cls._egress_signature(client):
            return False
        if (getattr(state, "execution_relay", "")
                != _CciSpawn._execution_relay_ref(client)):
            return False
        if wanted_mode == MITM_OBSERVATION_MODE:
            return getattr(state, "observation_mode",
                           MITM_OBSERVATION_MODE) == MITM_OBSERVATION_MODE
        return (getattr(state, "observation_mode", "") == wanted_mode
                and getattr(state, "provider", "") == provider
                and getattr(state, "launch_revision", "")
                == MANAGED_MCP_LAUNCH_REVISION)

    @staticmethod
    def _egress_signature(client) -> str:
        """The client's egress setup; an unresolvable one never matches."""
        from core.llm_egress import settings_for_client, signature
        try:
            return signature(settings_for_client(client))
        except ValueError:
            return "<unresolved>"

    def _start_new(self, user_id: str, conversation_id: str, agent_name: str,
                   service_id: str, model: str, client=None) -> AntigravityObserverSession:
        workdir = self._workdir(user_id, conversation_id, agent_name)
        observation_mode = self._observation_mode_for(client)
        managed = observation_mode == MANAGED_MCP_OBSERVATION_MODE
        provider = self._client_provider(client) or "antigravity-interactive"
        spec = managed_mcp_spec(provider) if managed else None
        # Relay execution (docs/RELAY_CLI_EXECUTION_PLAN.md): resolved first,
        # so a missing relay fails before any credential is written.
        relay_rt = (_CciSpawn._relay_runtime(
            client, user_id, conversation_id, agent_name, view="antigravity")
            if client is not None else None)
        if relay_rt is not None:
            relay_rt.prepare()
        if client is None:
            from core.llm_client import LLMClient
            setup_client = LLMClient(provider="gemini", config={"provider": "gemini"})
        else:
            setup_client = client
        original_agent_service = getattr(setup_client, "_agent_service", "") or ""
        setup_client._agent_service = service_id or original_agent_service
        setup_client._user_id = user_id
        setup_client._agent_name = agent_name
        try:
            setup_client._gemini_setup_credentials(workdir)
            self._write_antigravity_config(
                setup_client, workdir, user_id, conversation_id, agent_name,
                model, relay_runtime=relay_rt)
        finally:
            if client is not None:
                setup_client._agent_service = original_agent_service

        cert_dir = Path(workdir) / ".pawflow_ag" / "certs"
        certs = None
        if not managed:
            certs = generate_leaf(cert_dir, common_name=ANTIGRAVITY_BACKEND_HOST)
        from core.cli_process_config import shell_cli_environment
        # Egress through the user's relay (docs/LLM_EGRESS_RELAY.md). In MITM
        # mode the backend host is the in-container observer proxy: that hop
        # stays direct and the proxy's own upstream uses CONNECT.
        from core.llm_egress import (
            container_proxy_env, proxy_url, settings_for_client, signature)
        egress = settings_for_client(
            setup_client, user_id=user_id, conversation_id=conversation_id)
        egress_env = container_proxy_env(
            user_id, conversation_id, egress,
            extra_no_proxy=(() if managed else (ANTIGRAVITY_BACKEND_HOST,)))
        egress_proxy = (proxy_url(user_id, conversation_id, egress,
                                  for_container=True)
                        if egress and not managed else "")
        if relay_rt is not None:
            # The container reaches PawFlow through the relay's tunnel.
            egress_env = {key: relay_rt.runtime_url(str(value))
                          for key, value in egress_env.items()}
            egress_proxy = relay_rt.runtime_url(egress_proxy)
        cli_environment = shell_cli_environment(
            setup_client, managed=egress_env, user_id=user_id,
            conversation_id=conversation_id)
        log_dir = Path(workdir) / ".pawflow_ag" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_id = uuid.uuid4().hex[:12]
        log_path = str(log_dir / f"observer-{log_id}.jsonl")
        stderr_path = str(log_dir / f"proxy-{log_id}.stderr.log")

        hook_env: dict = {}
        session_token = ""  # nosec B105 - filled below in managed mode
        event_service = None

        def _unregister_failed_managed_session() -> None:
            if event_service is None or not session_token:
                return
            try:
                event_service.unregister_session(session_token)
            except Exception:
                logger.debug(
                    "[antigravity-interactive] failed launch event cleanup",
                    exc_info=True)

        if managed:
            # Managed MCP mode: the lifecycle hook is the only observation
            # channel. Register the event session first so the hook's
            # registration binds to a known conversation/agent.
            from core.docker_utils import get_host_ip
            from services.cc_interactive_event_service import (
                get_or_create_cc_interactive_event_service,
            )
            event_url, event_token, event_service = (
                get_or_create_cc_interactive_event_service())
            host_ip = get_host_ip()
            event_url = event_url.replace(
                "localhost", host_ip).replace("127.0.0.1", host_ip)
            if relay_rt is not None:
                event_url = relay_rt.runtime_url(event_url)
            session_token = uuid.uuid4().hex
            event_service.register_session(
                session_token, user_id=user_id,
                conversation_id=conversation_id, agent_name=agent_name,
                provider=provider,
                llm_service=service_id or original_agent_service,
                observation_mode=MANAGED_MCP_OBSERVATION_MODE)
            hook_env = {
                "PAWFLOW_CCI_SESSION_TOKEN": session_token,
                "PAWFLOW_CCI_EVENT_URL": event_url,
                "PAWFLOW_CCI_EVENT_TOKEN": event_token,
                "PAWFLOW_CCI_HOOK_CLIENT": spec.hook_client if spec else "agy",
                "PAWFLOW_CCI_INJECTED_PROMPTS": (
                    self._container_workdir(user_id, conversation_id, agent_name)
                    + "/.pawflow_ag/injected_prompts.jsonl"),
            }
            try:
                self._write_agy_managed_hooks(workdir)
            except Exception:
                _unregister_failed_managed_session()
                raise

        try:
            name = self._spawn_container(
                user_id=user_id, conversation_id=conversation_id,
                agent_name=agent_name, intercept=not managed,
                relay_runtime=relay_rt)
        except Exception:
            _unregister_failed_managed_session()
            raise
        physical_workdir = self._physical_container_workdir(user_id, conversation_id, agent_name)
        container_workdir = self._container_workdir(user_id, conversation_id, agent_name)
        try:
            if not managed:
                self._install_ca(name, physical_workdir)
                self._start_proxy(name=name, container_workdir=physical_workdir,
                                  log_path=log_path, stderr_path=stderr_path, certs=certs,
                                  egress_proxy=egress_proxy)
            self._start_agy_tmux(
                name=name, container_workdir=physical_workdir,
                cli_environment=cli_environment, hook_env=hook_env)
        except Exception:
            _docker(docker_cmd() + ["rm", "-f", name], capture_output=True, timeout=15)  # nosec B603
            _unregister_failed_managed_session()
            raise

        state = AntigravityObserverSession(
            key=(user_id, conversation_id, agent_name, service_id),
            name=name,
            workdir=workdir,
            container_workdir=container_workdir,
            log_path=log_path,
        )
        # Mode/provider identity lives on the session so reuse compatibility
        # and liveness can be decided without consulting the proxy log.
        state.observation_mode = observation_mode
        state.provider = provider
        state.launch_revision = MANAGED_MCP_LAUNCH_REVISION if managed else ""
        state.session_token = session_token
        state.egress = signature(egress)
        state.execution_relay = _CciSpawn._execution_relay_ref(client)
        state.runtime_id = relay_rt.runtime_id if relay_rt is not None else ""
        return state

    # Documented Antigravity hook events (https://antigravity.google/docs/hooks):
    # PreToolUse, PostToolUse, PreInvocation, PostInvocation, Stop. The managed
    # turn needs the prompt boundary (PreInvocation, before every model call)
    # and the end of the execution loop (Stop, whose payload names the
    # persistent transcript the final answer is read from).
    _AGY_MANAGED_HOOK_EVENTS = ("PreInvocation", "Stop")
    _AGY_HOOKS_JSON_NAME = "pawflow-managed"

    @classmethod
    def _write_agy_managed_hooks(cls, workdir: str) -> dict:
        """Write the managed lifecycle hooks into the isolated agy home.

        Shape per https://antigravity.google/docs/hooks: ``hooks.json`` maps a
        hook name to its events; ``PreInvocation``/``PostInvocation``/``Stop``
        list their command handlers directly under the event key (only the
        tool events use the ``{"matcher", "hooks": [...]}`` wrapper). The
        documented payload carries no event name, so each handler passes its
        event on the command line (``--event Stop``). Written to the shared
        ``.gemini/config/hooks.json`` (the location agy 1.0.15+ synchronizes
        between TUI and backend) and mirrored into the CLI settings.
        """
        hooks = {
            event: [{
                "type": "command",
                "command": ("python3 /opt/pawflow/cc_interactive_hook.py "
                            f"--event {event}"),
                "timeout": OBSERVATION_HOOK_TIMEOUT_SECONDS,
            }]
            for event in cls._AGY_MANAGED_HOOK_EVENTS
        }
        gemini_home = Path(workdir) / ".gemini"
        config_dir = gemini_home / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "hooks.json").write_text(
            json.dumps({cls._AGY_HOOKS_JSON_NAME: hooks}, indent=2) + "\n",
            encoding="utf-8")
        for settings_path in (gemini_home / "antigravity-cli" / "settings.json",
                              gemini_home / "settings.json"):
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings = cls._read_json(settings_path)
            settings["hooks"] = hooks
            settings_path.write_text(
                json.dumps(settings, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8")
        return hooks

    def _write_antigravity_config(self, client: "LLMClient", workdir: str, user_id: str,
                                  conversation_id: str, agent_name: str, model: str,
                                  relay_runtime=None) -> None:
        mcp_servers, _internal_token = client._gemini_acp_mcp_servers(user_id, conversation_id, agent_name)
        if relay_runtime is not None:
            # The MCP bridge reaches PawFlow through the relay's tunnel.
            mcp_servers = json.loads(relay_runtime.runtime_url(
                json.dumps(mcp_servers)))
        client._gemini_acp_write_settings(
            workdir, model=model or "", effort="", thinking_budget=0,
            temperature=0.7, max_tokens=0, mcp_servers=mcp_servers,
            mcp_cwd=self._container_workdir(user_id, conversation_id, agent_name),
        )
        gemini_home = Path(workdir) / ".gemini"
        config_dir = gemini_home / "config"
        projects_dir = config_dir / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        mcp_config = client._gemini_acp_settings_mcp_servers(
            mcp_servers, self._container_workdir(user_id, conversation_id, agent_name))
        (config_dir / "mcp_config.json").write_text(
            json.dumps(mcp_config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        (gemini_home / "mcp_config.json").write_text(
            json.dumps({"mcpServers": mcp_config}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        antigravity_dir = gemini_home / "antigravity"
        antigravity_dir.mkdir(parents=True, exist_ok=True)
        antigravity_mcp = self._antigravity_mcp_config(mcp_config)
        (antigravity_dir / "mcp_config.json").write_text(
            json.dumps(antigravity_mcp, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        antigravity_cli_dir = gemini_home / "antigravity-cli"
        antigravity_cli_dir.mkdir(parents=True, exist_ok=True)
        (antigravity_cli_dir / "mcp_config.json").write_text(
            json.dumps(antigravity_mcp, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        cli_settings_path = antigravity_cli_dir / "settings.json"
        cli_settings = self._read_json(cli_settings_path)
        trusted = cli_settings.get("trustedWorkspaces")
        if not isinstance(trusted, list):
            trusted = []
        container_workdir = self._container_workdir(user_id, conversation_id, agent_name)
        if container_workdir not in trusted:
            trusted.append(container_workdir)
        cli_permissions = cli_settings.get("permissions")
        if not isinstance(cli_permissions, dict):
            cli_permissions = {}
        cli_allow = cli_permissions.get("allow")
        if not isinstance(cli_allow, list):
            cli_allow = []
        for pattern in ("mcp(pawflow/*)", "mcp_pawflow_*", "mcp_*"):
            if pattern not in cli_allow:
                cli_allow.append(pattern)
        cli_permissions["allow"] = cli_allow
        cli_settings["enableTelemetry"] = False
        cli_settings["trustedWorkspaces"] = trusted
        cli_settings["permissions"] = cli_permissions
        cli_settings["mcpServers"] = mcp_config
        cli_settings["allowMCPServers"] = ["pawflow"]
        cli_settings["mcp"] = {"allowed": ["pawflow"]}
        cli_settings_path.write_text(
            json.dumps(cli_settings, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        settings_path = gemini_home / "settings.json"
        settings = self._read_json(settings_path)
        permissions = settings.get("permissions")
        if not isinstance(permissions, dict):
            permissions = {}
        allow = permissions.get("allow")
        if not isinstance(allow, list):
            allow = []
        if "mcp(pawflow/*)" not in allow:
            allow.append("mcp(pawflow/*)")
        for pattern in ("mcp_pawflow_*", "mcp_*"):
            if pattern not in allow:
                allow.append(pattern)
        permissions["allow"] = allow
        settings["permissions"] = permissions
        settings["mcpServers"] = mcp_config
        settings_path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        project_id = str(uuid.uuid5(uuid.NAMESPACE_URL, self._container_workdir(user_id, conversation_id, agent_name)))
        agents_dir = Path(workdir) / ".agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": mcp_config}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        project = {
            "id": project_id,
            "name": self._container_workdir(user_id, conversation_id, agent_name),
            "projectResources": {
                "resources": [{
                    "gitFolder": {
                        "folderUri": f"file://{self._container_workdir(user_id, conversation_id, agent_name)}",
                        "allowWrite": True,
                    }
                }]
            },
        }
        (projects_dir / f"{project_id}.json").write_text(
            json.dumps(project, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        keybindings = gemini_home / "antigravity-cli" / "keybindings.json"
        keybindings.parent.mkdir(parents=True, exist_ok=True)
        if not keybindings.exists():
            keybindings.write_text("{}\n", encoding="utf-8")
        self._write_workspace_rules(workdir)

    @staticmethod
    def _write_workspace_rules(workdir: str) -> None:
        rules_dir = Path(workdir) / ".agents" / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        (rules_dir / "pawflow-mcp.md").write_text(
            "# PawFlow MCP Tools\n\n"
            "Use the configured MCP server `pawflow` for filesystem, shell, search, edit, patch, browser, web, image, and desktop actions.\n"
            "Do not create custom WebSocket, HTTP, relay, or token-based clients to call PawFlow directly.\n"
            "If the MCP server or a required MCP tool is unavailable, report that MCP is unavailable instead of bypassing it.\n",
            encoding="utf-8",
        )

    @staticmethod
    def _antigravity_mcp_entry(entry: dict) -> dict:
        """Return the MCP server shape documented by Antigravity."""
        allowed = {
            "type", "command", "serverUrl", "args", "env", "cwd", "headers",
            "authProviderType", "oauth", "disabled", "disabledTools", "timeout", "trust",
        }
        return {k: v for k, v in (entry or {}).items() if k in allowed and v not in (None, "")}

    @classmethod
    def _antigravity_mcp_config(cls, mcp_config: dict) -> dict:
        """Return the Antigravity/Jetski MCP customization shape."""
        servers = []
        for name, entry in (mcp_config or {}).items():
            spec = cls._antigravity_mcp_entry(entry)
            spec["serverName"] = name
            spec.setdefault("disabled", False)
            servers.append(spec)
        return {"mcpServers": servers}

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            logging.getLogger(__name__).debug("Ignored exception", exc_info=True)
        return {}

    def _spawn_container(self, *, user_id: str, conversation_id: str, agent_name: str,
                         intercept: bool = True, relay_runtime=None) -> str:
        self._base_dir().mkdir(parents=True, exist_ok=True)
        project_root = Path(__file__).resolve().parents[1]
        if relay_runtime is not None:
            # On a relay host nothing is bind-mounted from the server: the
            # container mounts the Antigravity session view itself
            # (relay_runtime.start_session_view, view "antigravity").
            mounts = []
        else:
            sessions_host = translate_path(to_host_path(str(self._base_dir().resolve())))
            mounts = ["-v", f"{sessions_host}:/cc_sessions_host"]
        runtime_files = [
            (project_root / "tools" / "mcp_bridge.py", "/opt/pawflow/mcp_bridge.py"),
            (project_root / "core" / "tool_json.py", "/opt/pawflow/tool_json.py"),
            (project_root / "docker" / "pawflow_sdk" / "pawflow.py", "/opt/pawflow/pawflow.py"),
        ]
        if intercept:
            runtime_files += [
                (project_root / "tools" / "ag_observer_proxy.py", "/opt/pawflow/ag_observer_proxy.py"),
                (project_root / "tools" / "ag_observer_semantics.py", "/opt/pawflow/ag_observer_semantics.py"),
                (project_root / "tools" / "egress_connect.py", "/opt/pawflow/egress_connect.py"),
            ]
        else:
            # Managed MCP mode mounts the lifecycle hook (client-aware for
            # agy) instead of the observer proxy.
            runtime_files += [
                (project_root / "tools" / "cc_interactive_hook.py", "/opt/pawflow/cc_interactive_hook.py"),
            ]
        pkg_dir = project_root / "pawflow_relay"
        if not ca_private_key_is_host_only([m.split(":", 1)[0] for m in mounts if isinstance(m, str)]):
            raise RuntimeError("Refusing to mount Antigravity observer CA private key")

        owner = get_server_id()
        name = f"pf-{owner[:12]}-agyobs-{uuid.uuid4().hex[:8]}"
        image = os.environ.get("PAWFLOW_ANTIGRAVITY_IMAGE", os.environ.get("PAWFLOW_GEMINI_IMAGE", "pawflow-claude-code:latest"))
        host_redirect = (
            ["--add-host", f"{ANTIGRAVITY_BACKEND_HOST}:127.0.0.1"]
            if intercept else [])
        placement = (relay_runtime.run_args() if relay_runtime is not None
                     else apparmor_security_opts(image))
        run_args = [
            "-d", "--rm", "--name", name, "--init",
            *pawflow_container_labels("antigravity-observer"),
            *mounts,
            *host_redirect,
            "--add-host", "host.docker.internal:host-gateway",
            "--cap-add", "SYS_ADMIN",
            *placement,
            "--shm-size", "512m",
            "--tmpfs", "/tmp:rw,nosuid,size=512m",  # nosec B108 - Docker tmpfs mount target inside ephemeral container.
            "--user", "root",
            "--entrypoint", "/usr/bin/sleep",
            image,
            "infinity",
        ]
        if relay_runtime is not None:
            from core.cli_runtime import registry as _runtime_registry
            _runtime_registry.bind(name, relay_runtime.backend,
                                   on_release=relay_runtime.release)
        result = _docker(docker_cmd() + ["run"] + run_args,  # nosec B603
                         capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            if relay_runtime is not None:
                from core.cli_runtime import registry as _runtime_registry
                _runtime_registry.unbind(name)
            raise RuntimeError(f"Failed to spawn Antigravity observer container: {result.stderr[:500]}")
        if relay_runtime is None:
            self._copy_runtime_files(name, runtime_files, pkg_dir)
            _docker(docker_cmd() + ["exec", "--user", "root", name, "chronyd"],  # nosec B603
                    capture_output=True, timeout=5)
            return name
        try:
            relay_runtime.copy_in(
                name, runtime_files,
                packages=[(pkg_dir, "/opt/pawflow/pawflow_relay")])
            _docker(docker_cmd() + ["exec", "--user", "root", name, "chronyd"],  # nosec B603
                    capture_output=True, timeout=5)
            user_slot = "/".join(self._physical_container_workdir(
                user_id, conversation_id, agent_name).split("/")[:3])
            relay_runtime.start_session_view(name, user_slot)
        except Exception:
            _docker(docker_cmd() + ["rm", "-f", name],  # nosec B603
                    capture_output=True, timeout=15)
            raise
        return name

    @staticmethod
    def _copy_runtime_files(name: str, files: list[tuple[Path, str]], pkg_dir: Path) -> None:
        mkdir = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", "root", name, "mkdir", "-p", "/opt/pawflow"],
            capture_output=True, text=True, timeout=10)
        if mkdir.returncode != 0:
            raise RuntimeError(f"Failed to prepare Antigravity observer runtime dir: {mkdir.stderr[:300]}")
        for src, dst in files:
            if not src.exists():
                continue
            cp = _docker(  # nosec B603
                docker_cmd() + ["cp", str(src), f"{name}:{dst}"],
                capture_output=True, text=True, timeout=15)
            if cp.returncode != 0:
                raise RuntimeError(f"Failed to copy {src.name} into Antigravity observer container: {cp.stderr[:300]}")
        if pkg_dir.is_dir():
            cp = _docker(  # nosec B603
                docker_cmd() + ["cp", str(pkg_dir), f"{name}:/opt/pawflow/pawflow_relay"],
                capture_output=True, text=True, timeout=30)
            if cp.returncode != 0:
                raise RuntimeError(f"Failed to copy pawflow_relay into Antigravity observer container: {cp.stderr[:300]}")

    def _install_ca(self, name: str, container_workdir: str) -> None:
        ca_path = f"{container_workdir}/.pawflow_ag/certs/pawflow-ca.crt"
        cmd = f"cp {shlex.quote(ca_path)} /usr/local/share/ca-certificates/pawflow-ag.crt && update-ca-certificates"
        r = _docker(docker_cmd() + ["exec", "--user", "root", name, "bash", "-lc", cmd],  # nosec B603
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to install Antigravity observer CA: {r.stderr[:300]}")

    def _start_proxy(self, *, name: str, container_workdir: str, log_path: str,
                     stderr_path: str = "", certs=None,
                     egress_proxy: str = "") -> None:
        # With egress the backend name is resolved by the relay, never here.
        ips = [] if egress_proxy else self._resolve_upstream_ips()
        container_log = self._container_session_path(log_path)
        container_stderr = self._container_session_path(stderr_path or f"{log_path}.stderr.log")
        if stderr_path:
            stderr_file = Path(stderr_path)
            stderr_file.parent.mkdir(parents=True, exist_ok=True)
            stderr_file.write_text(
                f"starting Antigravity observer proxy in {name}; "
                f"log={container_log}; upstream={ANTIGRAVITY_BACKEND_HOST}\n",
                encoding="utf-8",
            )
        env = [
            "-e", f"PAWFLOW_AG_OBSERVER_LOG={container_log}",
            "-e", f"PAWFLOW_AG_OBSERVER_STDERR={container_stderr}",
            "-e", f"PAWFLOW_AG_UPSTREAM_IPS={','.join(ips)}",
            "-e", f"PAWFLOW_AG_LEAF_CERT={container_workdir}/.pawflow_ag/certs/{Path(certs.cert_path).name}",
            "-e", f"PAWFLOW_AG_LEAF_KEY={container_workdir}/.pawflow_ag/certs/{Path(certs.key_path).name}",
        ]
        if egress_proxy:
            env += ["-e", f"PAWFLOW_EGRESS_PROXY={egress_proxy}"]
        for key in ("PAWFLOW_AG_OBSERVER_LOG_B64", "PAWFLOW_AG_OBSERVER_MAX_B64_BYTES"):
            value = os.environ.get(key)
            if value:
                env += ["-e", f"{key}={value}"]
        for key in ("PAWFLOW_AG_OBSERVER_STDERR_MAX_BYTES",
                    "PAWFLOW_AG_OBSERVER_STDERR_CHECK_SECONDS"):
            value = os.environ.get(key)
            if value:
                env += ["-e", f"{key}={value}"]
        r = _docker(  # nosec B603
            docker_cmd() + ["exec", "-d", "--user", "root", *env, name,
                            "bash", "-lc",
                            f"exec python3 /opt/pawflow/ag_observer_proxy.py >> {shlex.quote(container_stderr)} 2>&1"],
            capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to start Antigravity observer proxy: {r.stderr[:300]}")
        self._wait_for_proxy_start(log_path, stderr_path=stderr_path)

    def _container_session_path(self, path: str) -> str:
        rel = Path(path).resolve().relative_to(self._base_dir().resolve())
        return "/cc_sessions/" + rel.as_posix()

    def _start_agy_tmux(self, *, name: str, container_workdir: str,
                        cli_environment: str = "",
                        hook_env: dict | None = None) -> None:
        parts = container_workdir.lstrip("/").split("/")
        if len(parts) < 3 or parts[0] != "cc_sessions_host":
            raise ValueError(f"container_workdir must look like /cc_sessions_host/<user>/<conv>/<agent>; got {container_workdir!r}")
        user_slot = "/cc_sessions_host/" + parts[1]
        ns_workdir = "/cc_sessions/" + "/".join(parts[2:])
        agy_bin = os.environ.get("PAWFLOW_ANTIGRAVITY_BIN", "agy")
        quoted_cmd = " ".join(shlex.quote(a) for a in [agy_bin, "--dangerously-skip-permissions"])
        drop_privs = f"setpriv --reuid={self.run_uid} --regid={self.run_gid} --clear-groups --"
        # Managed MCP mode hands the lifecycle hook its event-service
        # credentials through the CLI's environment, exactly like the CCI
        # and Codex launchers do.
        hook_env_str = "".join(
            f"{key}={shlex.quote(str(value))} "
            for key, value in sorted((hook_env or {}).items()) if value)
        shell = (
            "mkdir -p /cc_sessions && "
            f"mount --bind {shlex.quote(user_slot)} /cc_sessions && "
            f"cd {shlex.quote(ns_workdir)} && ("
            f"{drop_privs} tmux kill-session -t pawflow-agy 2>/dev/null || true; "
            f"{drop_privs} tmux new-session -d -s pawflow-agy -x 220 -y 50 "
            f"'env {cli_environment + ' ' if cli_environment else ''}"
            f"HOME={shlex.quote(ns_workdir)} "
            f"GEMINI_CLI_HOME={shlex.quote(ns_workdir)} "
            f"{hook_env_str}"
            f"CASCADE_ENABLE_MCP_TOOLS=true "
            f"USER=pawflow TERM=xterm-256color "
            f"{quoted_cmd}'; "
            # Pin the window size so the webchat tmux viewer attaching/detaching
            # never resizes the agent's terminal (a mid-turn SIGWINCH reflows
            # the TUI and corrupts the in-flight capture). Same fix as the CCI
            # pool; the viewer is a passive, letterboxed view of the fixed pane.
            f"{drop_privs} tmux set-window-option -t pawflow-agy window-size manual 2>/dev/null || true; "
            f"{drop_privs} tmux set-window-option -t pawflow-agy aggressive-resize off 2>/dev/null || true)"
        )
        r = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", "root", name,
                            "setsid", "--wait", "unshare", "-m",
                            "--propagation", "unchanged", "--",
                            "bash", "-lc", shell],
            capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to start Antigravity tmux: {r.stderr[:500]}")
        probe = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", self._user_spec(), name,
                            "tmux", "has-session", "-t", "pawflow-agy"],
            capture_output=True, text=True, timeout=10)
        if probe.returncode != 0:
            raise RuntimeError(
                "Antigravity tmux session exited during startup: "
                f"{(probe.stderr or probe.stdout or '').strip()[:500]}")
        self._prime_agy_mcp(name)

    def _prime_agy_mcp(self, name: str) -> None:
        if os.environ.get("PAWFLOW_AGY_SKIP_MCP_PRIME", "").lower() in {"1", "true", "yes"}:
            return
        prime = (
            "sleep 1; "
            "tmux set-buffer -t pawflow-agy -- /mcp && "
            "tmux paste-buffer -t pawflow-agy && "
            "tmux send-keys -t pawflow-agy Enter && "
            "sleep 1; "
            "tmux send-keys -t pawflow-agy Enter && "
            "sleep 0.2; "
            "tmux send-keys -t pawflow-agy Escape"
        )
        r = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", self._user_spec(), name, "bash", "-lc", prime],
            capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            logger.warning(
                "Antigravity MCP priming failed for %s: %s",
                name, (r.stderr or r.stdout or "").strip()[:500])

    @staticmethod
    def _resolve_upstream_ips() -> list[str]:
        infos = socket.getaddrinfo(ANTIGRAVITY_BACKEND_HOST, 443, type=socket.SOCK_STREAM)
        seen = []
        for info in infos:
            ip = info[4][0]
            if ip not in seen and ip != "127.0.0.1":
                seen.append(ip)
        return seen

    @staticmethod
    def _is_alive(name: str) -> bool:
        try:
            result = _docker(  # nosec B603
                docker_cmd() + ["inspect", "-f", "{{.State.Running}}", name],
                capture_output=True, text=True, timeout=5)
            return result.stdout.strip() == "true"
        except Exception:
            return False

    def _is_usable(self, state: AntigravityObserverSession) -> bool:
        """Whether a live session can take the next turn.

        MITM mode needs the observer proxy to have started (its log is the
        response source). Managed MCP mode has no proxy: the container and
        the ``pawflow-agy`` tmux session are the whole runtime, and the
        proxy log is never consulted.
        """
        if getattr(state, "observation_mode", MITM_OBSERVATION_MODE) \
                == MANAGED_MCP_OBSERVATION_MODE:
            return self._is_alive(state.name) and self._tmux_is_alive(state.name)
        return self._is_alive(state.name) and self._proxy_log_ready(state.log_path)

    def _tmux_is_alive(self, name: str) -> bool:
        """Whether the ``pawflow-agy`` tmux session still exists."""
        try:
            result = _docker(  # nosec B603
                docker_cmd() + ["exec", "--user", self._user_spec(), name,
                                "tmux", "has-session", "-t", "pawflow-agy"],
                capture_output=True, text=True, timeout=5, check=False)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def session_is_live(self, name: str) -> bool:
        """Whether the managed Agy container and tmux session are alive."""
        return self._is_alive(name) and self._tmux_is_alive(name)

    @staticmethod
    def _proxy_log_ready(log_path: str) -> bool:
        path = Path(log_path)
        if not path.is_file():
            return False
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (event.get("type") == "proxy_start"
                        and event.get("upstream_host") == ANTIGRAVITY_BACKEND_HOST):
                    return True
        except OSError:
            return False
        return False

    def _wait_for_proxy_start(self, log_path: str, timeout: float = 3.0,
                              stderr_path: str = "") -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._proxy_log_ready(log_path):
                return
            time.sleep(0.05)
        detail = ""
        if stderr_path:
            try:
                stderr = Path(stderr_path).read_text(encoding="utf-8", errors="replace").strip()
                if stderr:
                    detail = f": {stderr[-500:]}"
            except OSError:
                pass
        raise RuntimeError(f"Antigravity observer proxy did not write proxy_start{detail}")

    def kill(self, state: AntigravityObserverSession) -> None:
        state.manual_ingest_stop.set()
        kill_result = _docker(  # nosec B603
            docker_cmd() + ["kill", "--signal=KILL", state.name],
            capture_output=True, timeout=10)
        if kill_result.returncode != 0 and self._is_alive(state.name):
            logger.warning(
                "[antigravity-interactive] docker kill -9 failed for %s: %s",
                state.name, self._command_error("docker kill -9", kill_result))
        rm_result = _docker(  # nosec B603
            docker_cmd() + ["rm", "-f", state.name], capture_output=True, timeout=15)
        if rm_result.returncode != 0:
            logger.warning(
                "[antigravity-interactive] docker rm -f failed for %s: %s",
                state.name, self._command_error("docker rm -f", rm_result))
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not self._is_alive(state.name):
                break
            time.sleep(0.05)
        else:
            logger.warning(
                "[antigravity-interactive] container still alive after kill: %s",
                state.name)
        with self._lock:
            # Only if the registry still holds THIS session. A caller that
            # evicted it first (start / ensure_started pop the stale entry,
            # release the lock, then run before_launch and the relaunch) leaves
            # the key free for seconds: the cold retry, or another thread, can
            # register a replacement under it before this kill returns. An
            # unconditional pop would drop that replacement from the registry
            # while its container keeps running -- untracked, unkillable, the
            # very orphan this cleanup exists to prevent.
            if self._sessions.get(state.key) is state:
                self._sessions.pop(state.key, None)
        if state.session_token:
            try:
                from services.cc_interactive_event_service import (
                    get_or_create_cc_interactive_event_service,
                )
                get_or_create_cc_interactive_event_service()[2].unregister_session(
                    state.session_token)
            except Exception:
                logger.debug(
                    "[antigravity-interactive] event session cleanup failed",
                    exc_info=True)

    def kill_session(self, user_id: str, conversation_id: str,
                     agent_name: str, service_id: str = "") -> bool:
        """Evict and kill one Agy session by its managed-pool identity."""
        key = (user_id, conversation_id, agent_name, service_id or "")
        with self._lock:
            state = self._sessions.pop(key, None)
        if state is None:
            return False
        self.kill(state)
        return True

    def destroy_ephemeral(self, state: AntigravityObserverSession) -> None:
        """Destroy exactly one ephemeral session and its runtime directory."""
        if state is None:
            return
        with self._lock:
            if self._sessions.get(state.key) is state:
                self._sessions.pop(state.key, None)
        self.kill(state)
        try:
            root = self._base_dir().resolve()
            workdir = Path(state.workdir).resolve()
            if workdir == root or root not in workdir.parents:
                raise ValueError(
                    f"ephemeral workdir escapes session root: {workdir}")
            stale = workdir.with_name(
                f".stale-ephemeral-{workdir.name}-{uuid.uuid4().hex[:8]}")
            if workdir.exists():
                workdir.replace(stale)
                shutil.rmtree(stale, ignore_errors=True)
            parent = workdir.parent
            while parent != root and root in parent.parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            logger.info(
                "[antigravity-ephemeral] destroyed session runtime: %s",
                workdir)
        except Exception:
            logger.debug(
                "[antigravity-ephemeral] runtime cleanup failed: %s",
                state.workdir, exc_info=True)
