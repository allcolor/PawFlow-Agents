"""Container spawn/build machinery for InteractiveClaudeCodePool: leaf-cert
generation, docker run, runtime-file copy, CA install, proxy + tmux start, and
liveness checks. Also holds the InteractiveContainer state dataclass.

Split out of claude_code_interactive_pool.py as a leaf mixin so the pool file
stays <= 800 lines. Spawn methods rely on host state/methods provided by
InteractiveClaudeCodePool (self._lock, self._containers, self._fmt_key,
self._kill_container, self._user_spec, self._container_workdir, etc.).
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import socket
import subprocess  # nosec B404
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from core.cc_interactive_certs import generate_leaf, ca_private_key_is_host_only
from core.docker_utils import (get_host_ip, get_server_id,
                               pawflow_container_labels, to_host_path,
                               translate_path)
from core.apparmor import apparmor_security_opts
from core.managed_mcp_spec import (
    MANAGED_MCP_LAUNCH_REVISION, MANAGED_MCP_OBSERVATION_MODE,
    MITM_OBSERVATION_MODE, managed_mcp_observation_mode, managed_mcp_spec)
import core.paths as _paths

# Where the shell that starts the proxy appends its stderr, inside the
# container. The proxy is told the same path so its own size guard can keep the
# file off the 512 MB /tmp tmpfs; one literal, both sides.
CCI_PROXY_LOG = "/tmp/cci_proxy.log"  # nosec B108 - container-local tmpfs capture file.
# Command timeout of the lifecycle hooks (UserPromptSubmit, Stop, compaction,
# SessionEnd). tools/cc_interactive_hook.py keeps its delivery deadline below it.
OBSERVATION_HOOK_TIMEOUT_SECONDS = 30

logger = logging.getLogger(__name__)


def docker_cmd():
    """Resolve docker_cmd through the pool module at call time so tests that
    monkeypatch core.claude_code_interactive_pool.docker_cmd still take effect
    after the spawn methods moved here."""
    import core.claude_code_interactive_pool as _pool
    return _pool.docker_cmd()


def _docker(cmd, **kwargs):
    """``subprocess.run(cmd)`` for a docker command, on the relay host when
    the container it names was started there (core/cli_runtime/registry)."""
    from core.cli_runtime.registry import docker_run
    prefix = docker_cmd()
    return docker_run(
        list(cmd[len(prefix):]),
        lambda args, **kw: subprocess.run(prefix + args, **kw),  # nosec B603
        **kwargs)


@dataclass
class InteractiveContainer:
    key: tuple[str, str, str, str]
    name: str
    workdir: str
    container_workdir: str
    session_token: str
    event_service_id: str
    internal_token: str
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    # Turns currently running against this session. The idle sweeper only
    # sees `last_used`, which is bumped by observed proxy events; a turn
    # where the CLI works locally for a long time (a slow tool, a long
    # command) emits none, so an ACTIVE session used to look idle and was
    # evicted mid-turn. A turn in flight is never idle, whatever the TTL.
    in_flight: int = 0
    initial_context_loaded: bool = False
    proxy_started: bool = False
    claude_started: bool = False
    # Set once the Claude Code TUI has drawn its input prompt and is ready
    # to accept a pasted message. Stays False until the first send confirms
    # readiness, which gates the cold-start paste race (see send_text).
    prompt_ready: bool = False
    last_error: str = ""
    # Text of the last paste that failed. A `docker exec` killed by its
    # timeout still runs in the container, so that paste may land later;
    # the next send empties the input box of it first.
    unconfirmed_paste: str = ""
    # Text of the paste being submitted right now (Codex): an Enter is pressed
    # only while the composer holds it, never on whatever else is there.
    expected_paste: str = ""
    # A queued notice has no submission verifier: its Enter must reach tmux.
    queued_paste_pending: bool = False
    # Session-scoped dedup of observed tool_use/tool_result ids. A live
    # Claude Code session replays its full context (every prior tool_use
    # and tool_result block) on each API request, so the proxy re-emits
    # them every turn. These sets live on the session — not the per-turn
    # _CCITurnCoordinator — so an id seen on an earlier turn is never
    # re-emitted and re-appended to the PawFlow context.
    emitted_tool_use_ids: set = field(default_factory=set)
    emitted_tool_result_ids: set = field(default_factory=set)
    # One paste at a time: a user interrupt, a queued delegate and a turn
    # prompt must never interleave their keystrokes in the same composer.
    # Re-entrant because provider overrides call the base send under it.
    send_lock: threading.RLock = field(default_factory=threading.RLock)
    # Credential-pool coordinates captured at spawn so teardown can release the
    # exclusive slot (1 login = 1 live container) and recover any CLI-rotated
    # OAuth refresh_token back to the right pool slot. Defaults keep back-compat
    # for tests that construct a bare InteractiveContainer.
    service_id: str = ""
    svc_pool_idx: int = -1
    user_id: str = ""
    conv_id: str = ""
    # The concrete LLM provider this session was launched for and how its
    # turns are observed. The pool key stays (user, conv, agent, service);
    # reuse compatibility compares these instead, so a service switched from
    # an interactive provider to its managed MCP twin (or back) recreates the
    # session rather than mutating a running CLI's wiring.
    provider: str = "claude-code-interactive"
    observation_mode: str = MITM_OBSERVATION_MODE
    launch_revision: str = ""
    # core.llm_egress.signature of the service at launch ("" = direct).
    egress: str = ""
    # cli_execution_relay of the service at launch ("" = server Docker) and
    # the runtime id of a relay-hosted container (its session-view token).
    execution_relay: str = ""
    runtime_id: str = ""



class _InteractiveContainerSpawnMixin:
    """Container build/start machinery for InteractiveClaudeCodePool."""

    @staticmethod
    def _session_root():
        return _paths.CLAUDE_SESSIONS_DIR

    @staticmethod
    def _container_kind() -> str:
        return "cci"

    @staticmethod
    def _container_name_tag() -> str:
        return "cci"

    @staticmethod
    def _container_image() -> str:
        return os.environ.get(
            "PAWFLOW_CLAUDE_CODE_IMAGE", "pawflow-claude-code:latest")

    @staticmethod
    def _client_provider(client) -> str:
        """The client's concrete provider name, or '' when it has none.

        Only a real string counts: test doubles expose attribute mocks, and a
        mock must never read as a provider change that kills a live session.
        """
        value = getattr(client, "provider", "")
        return value if isinstance(value, str) else ""

    @classmethod
    def _observation_mode_for(cls, client) -> str:
        return managed_mcp_observation_mode(cls._client_provider(client))

    @classmethod
    def _session_compatible(cls, state: InteractiveContainer, client) -> bool:
        """Whether a live session may serve a turn from ``client``.

        The pool key is unchanged; this is the additional check the managed
        MCP plan requires: same concrete provider, same observation mode and
        the same managed launch revision. A client without a provider name
        has no opinion and keeps the session.
        """
        provider = cls._client_provider(client)
        if not provider:
            return True
        if getattr(state, "egress", "") != cls._egress_signature(client):
            return False
        if getattr(state, "execution_relay", "") != cls._execution_relay_ref(client):
            return False
        wanted_mode = managed_mcp_observation_mode(provider)
        wanted_revision = (MANAGED_MCP_LAUNCH_REVISION
                           if wanted_mode == MANAGED_MCP_OBSERVATION_MODE
                           else "")
        return (getattr(state, "provider", "") == provider
                and getattr(state, "observation_mode", MITM_OBSERVATION_MODE)
                == wanted_mode
                and getattr(state, "launch_revision", "") == wanted_revision)

    @staticmethod
    def _egress_signature(client) -> str:
        """The client's egress setup; an unresolvable one never matches."""
        from core.llm_egress import settings_for_client, signature
        try:
            return signature(settings_for_client(client))
        except ValueError:
            return "<unresolved>"

    @staticmethod
    def _execution_relay_ref(client) -> str:
        """The service's cli_execution_relay as configured ("" = server)."""
        getter = getattr(client, "_cfg", None)
        raw = getter("cli_execution_relay", "") if callable(getter) else ""
        return raw.strip() if isinstance(raw, str) else ""

    @staticmethod
    def _relay_runtime(client, user_id: str, conversation_id: str,
                       agent_name: str, view: str = "sessions"):
        """RelayRuntime of a relay-executed service, else None (server)."""
        getter = getattr(client, "_cfg", None)
        if not callable(getter):
            return None
        from core.cli_runtime.relay_runtime import resolve_relay_runtime
        return resolve_relay_runtime(
            getter, user_id=user_id, conversation_id=conversation_id,
            agent_name=agent_name, view=view)

    @staticmethod
    def _egress_launch(client, user_id: str, conversation_id: str, *,
                       mitm_hosts=()) -> tuple:
        """(signature, CLI proxy env, MITM upstream proxy URL) for a launch.

        LLM egress through the user's relay: the CLI's whole traffic and the
        MITM's upstream go through PawFlow's CONNECT proxy. ``mitm_hosts``
        are vendor hosts mapped to the in-container MITM: that hop must stay
        direct, and only a MITM session has them. Fixed at launch;
        ``_session_compatible`` recreates the session when it changes.
        """
        from core.llm_egress import (
            container_proxy_env, proxy_url, settings_for_client, signature)
        egress = settings_for_client(
            client, user_id=user_id, conversation_id=conversation_id)
        env = container_proxy_env(user_id, conversation_id, egress,
                                  extra_no_proxy=mitm_hosts)
        upstream_proxy = (proxy_url(user_id, conversation_id, egress,
                                    for_container=True)
                          if egress and mitm_hosts else "")
        return signature(egress), env, upstream_proxy

    @staticmethod
    def _anthropic_base_url(client) -> str:
        base_url = getattr(client, "base_url", "")
        if callable(base_url):
            base_url = base_url()
        elif isinstance(base_url, property):
            base_url = ""
        return str(base_url or "").strip().rstrip("/")

    @staticmethod
    def _anthropic_api_key(client) -> str:
        # Mirror _claude_code_env's api_key resolution so the interactive
        # container receives the same key the -p subprocess gets. Without this,
        # API-key mode fails authentication_failed: _setup_credentials writes
        # no .credentials.json in api-key mode, and the tmux env never set
        # ANTHROPIC_API_KEY, so Claude Code inside the container had no
        # credentials at all.
        api_key = getattr(client, "api_key", "")
        if callable(api_key):
            api_key = api_key()
        elif isinstance(api_key, property):
            api_key = ""
        return str(api_key or "")

    @classmethod
    def _anthropic_endpoint(cls, client) -> tuple[str, int, str, str, int]:
        base_url = cls._anthropic_base_url(client)
        if not base_url:
            return "api.anthropic.com", 443, "https", "", 443
        parsed = urlparse(base_url if "//" in base_url else "https://" + base_url)
        scheme = (parsed.scheme or "https").lower()
        if scheme not in ("http", "https", "ws", "wss"):
            raise ValueError(
                "claude-code-interactive MITM requires an HTTP(S) base_url; "
                f"got {base_url!r}")
        host = parsed.hostname or "api.anthropic.com"
        upstream_port = parsed.port or (443 if scheme in ("https", "wss") else 80)
        listen_port = upstream_port
        netloc = parsed.netloc or host
        if scheme in ("http", "ws"):
            if parsed.port:
                netloc = f"{host}:{parsed.port}"
            else:
                netloc = host
        normalized = f"https://{netloc}{(parsed.path or '').rstrip('/')}"
        upstream_scheme = "https" if scheme in ("https", "wss") else "http"
        return host, upstream_port, upstream_scheme, normalized.rstrip("/"), listen_port

    def _start_new(self, client, model: str, user_id: str, conversation_id: str,
                   agent_name: str, key: tuple[str, str, str, str],
                   pool_index: int = -1) -> InteractiveContainer:
        from services.cc_interactive_event_service import get_or_create_cc_interactive_event_service

        workdir = client._get_session_workdir(conversation_id, agent_name, user_id)
        # Relay execution (docs/RELAY_CLI_EXECUTION_PLAN.md): resolved first,
        # so a missing relay fails before any credential slot is touched.
        relay_rt = self._relay_runtime(client, user_id, conversation_id, agent_name)
        if relay_rt is not None:
            relay_rt.prepare()
        # pool_index is claimed exclusively by ensure_started (1 login = 1 live
        # container) so two concurrent containers never share a single-use OAuth
        # refresh_token. -1 only when called outside the pool (legacy/tests).
        client._setup_credentials(workdir, pool_index=pool_index,
                                   user_id=user_id, conversation_id=conversation_id)
        mcp_path, internal_token = client._setup_mcp_config(workdir, user_id, conversation_id, agent_name)
        if relay_rt is not None:
            # The container reaches PawFlow through the relay's tunnel.
            mcp_file = Path(workdir) / ".mcp.json"
            if mcp_file.is_file():
                mcp_file.write_text(relay_rt.runtime_url(
                    mcp_file.read_text(encoding="utf-8")), encoding="utf-8")
        observation_mode = self._observation_mode_for(client)
        managed = observation_mode == MANAGED_MCP_OBSERVATION_MODE
        provider = self._client_provider(client) or "claude-code-interactive"
        spec = managed_mcp_spec(provider) if managed else None
        cert_dir = Path(workdir) / ".pawflow_cci" / "certs"
        if managed:
            # Managed MCP mode: the official CLI talks to its configured or
            # native vendor endpoint itself. No leaf certificate, no CA, no
            # host redirection, no proxy -- lifecycle hooks are the only
            # observation channel.
            upstream_host, upstream_port, upstream_scheme = "", 0, ""
            anthropic_base_url = self._anthropic_base_url(client)
            listen_port = 0
        else:
            (upstream_host, upstream_port, upstream_scheme,
             anthropic_base_url, listen_port) = self._anthropic_endpoint(client)
        anthropic_api_key = self._anthropic_api_key(client)
        egress_sig, egress_env, egress_proxy = self._egress_launch(
            client, user_id, conversation_id,
            mitm_hosts=(() if managed
                        else (upstream_host, "api.anthropic.com")))
        if relay_rt is not None:
            egress_env = {key: relay_rt.runtime_url(str(value))
                          for key, value in egress_env.items()}
            egress_proxy = relay_rt.runtime_url(egress_proxy)
            anthropic_base_url = relay_rt.runtime_url(anthropic_base_url)
        from core.cli_process_config import shell_cli_environment
        cli_environment = shell_cli_environment(
            client, managed=egress_env, user_id=user_id,
            conversation_id=conversation_id)
        if not managed:
            generate_leaf(
                cert_dir,
                common_name=upstream_host,
                extra_dns=(() if upstream_host == "api.anthropic.com" else ("api.anthropic.com",)),
            )  # writes leaf cert/key + CA into cert_dir (side effect)

        event_url, event_token, event_service = get_or_create_cc_interactive_event_service()
        host_ip = get_host_ip()
        event_url = event_url.replace("localhost", host_ip).replace("127.0.0.1", host_ip)
        if relay_rt is not None:
            event_url = relay_rt.runtime_url(event_url)
        session_token = uuid.uuid4().hex
        event_service.register_session(
            session_token,
            user_id=user_id,
            conversation_id=conversation_id,
            agent_name=agent_name,
            provider=provider,
            llm_service=getattr(client, "_agent_service", "") or "",
            observation_mode=observation_mode,
        )

        name = self._spawn_container(
            user_id=user_id, conversation_id=conversation_id,
            agent_name=agent_name, upstream_host=upstream_host,
            intercept=not managed, relay_runtime=relay_rt)
        physical_container_workdir = self._physical_container_workdir(
            user_id, conversation_id, agent_name)
        container_workdir = self._container_workdir(user_id, conversation_id, agent_name)
        state = InteractiveContainer(
            key=key,
            name=name,
            workdir=workdir,
            container_workdir=container_workdir,
            session_token=session_token,
            event_service_id=getattr(event_service, "service_id", ""),
            internal_token=internal_token,
            service_id=getattr(client, "_agent_service", "") or "",
            svc_pool_idx=pool_index,
            user_id=user_id,
            conv_id=conversation_id,
            provider=provider,
            observation_mode=observation_mode,
            launch_revision=MANAGED_MCP_LAUNCH_REVISION if managed else "",
            egress=egress_sig,
            execution_relay=self._execution_relay_ref(client),
            runtime_id=relay_rt.runtime_id if relay_rt is not None else "",
        )

        try:
            self._write_hook_settings(
                workdir, anthropic_api_key=anthropic_api_key)
            if not managed:
                self._install_ca(name, physical_container_workdir)
                self._start_proxy(
                    name=name,
                    container_workdir=physical_container_workdir,
                    session_token=session_token,
                    event_url=event_url,
                    event_token=event_token,
                    internal_token=internal_token,
                    upstream_host=upstream_host,
                    upstream_port=upstream_port,
                    upstream_scheme=upstream_scheme,
                    listen_port=listen_port,
                    egress_proxy=egress_proxy,
                )
                state.proxy_started = True
            self._start_claude_tmux(
                name=name,
                container_workdir=physical_container_workdir,
                mcp_path=f"{container_workdir}/.mcp.json",
                model=model,
                effort=client._cfg("effort", "") if hasattr(client, "_cfg") else "",
                ca_path=("" if managed else
                         f"{container_workdir}/.pawflow_cci/certs/pawflow-ca.crt"),
                session_token=session_token,
                event_url=event_url,
                event_token=event_token,
                internal_token=internal_token,
                anthropic_base_url=anthropic_base_url,
                anthropic_api_key=anthropic_api_key,
                cli_environment=cli_environment,
                hook_client=spec.hook_client if spec else "",
            )
            state.claude_started = True
        except Exception:
            _docker(docker_cmd() + ["rm", "-f", name], capture_output=True, timeout=15)  # nosec B603
            raise
        return state

    # Files a managed MCP session never receives: they exist only to observe
    # vendor traffic. Copying them would be harmless, but their absence is
    # what a negative launch test can prove.
    _INTERCEPTION_RUNTIME_FILES = (
        "cc_interactive_proxy.py", "cc_interactive_observers.py",
        "cc_interactive_ws.py", "egress_connect.py",
    )

    def _spawn_container(self, *, user_id: str = "", conversation_id: str = "",
                         agent_name: str = "", upstream_host: str = "api.anthropic.com",
                         intercept: bool = True, relay_runtime=None) -> str:
        session_root = self._session_root()
        session_root.mkdir(parents=True, exist_ok=True)
        project_root = Path(__file__).resolve().parents[1]
        sessions_host = translate_path(to_host_path(str(session_root.resolve())))
        mounts = ["-v", f"{sessions_host}:/cc_sessions_host"]
        runtime_files = [
            (project_root / "tools" / "mcp_bridge.py", "/opt/pawflow/mcp_bridge.py"),
            (project_root / "core" / "tool_json.py", "/opt/pawflow/tool_json.py"),
            (project_root / "tools" / "cc_interactive_filters.py", "/opt/pawflow/cc_interactive_filters.py"),
            (project_root / "tools" / "cc_interactive_proxy.py", "/opt/pawflow/cc_interactive_proxy.py"),
            (project_root / "tools" / "egress_connect.py", "/opt/pawflow/egress_connect.py"),
            (project_root / "tools" / "cc_interactive_common.py", "/opt/pawflow/cc_interactive_common.py"),
            (project_root / "tools" / "cc_interactive_observers.py", "/opt/pawflow/cc_interactive_observers.py"),
            (project_root / "tools" / "cc_interactive_ws.py", "/opt/pawflow/cc_interactive_ws.py"),
            (project_root / "tools" / "cc_interactive_hook.py", "/opt/pawflow/cc_interactive_hook.py"),
            (project_root / "docker" / "pawflow_sdk" / "pawflow.py", "/opt/pawflow/pawflow.py"),
        ]
        if not intercept:
            runtime_files = [
                (src, dst) for src, dst in runtime_files
                if src.name not in self._INTERCEPTION_RUNTIME_FILES]
        pkg_dir = project_root / "pawflow_relay"
        if relay_runtime is not None:
            # On a relay host nothing is bind-mounted from the server: the
            # container mounts its session view, /filestore and /skills
            # itself (relay_runtime.start_session_view).
            mounts = []
        else:
            # Bind-mount the skill repository scope dirs read-only so SKILL.md
            # asset references (${CLAUDE_SKILL_DIR}/...) resolve inside the
            # persistent interactive container, like the batch claude-code pool.
            try:
                from core.cli_workspace_mounts import build_skill_mount_args
                mounts += build_skill_mount_args(
                    conversation_id, agent_name, user_id=user_id)
            except Exception:
                logger.debug("[cci-live] skill mount args failed", exc_info=True)
        if not ca_private_key_is_host_only([m.split(":", 1)[0] for m in mounts if isinstance(m, str)]):
            raise RuntimeError("Refusing to mount CC interactive CA private key")

        owner = get_server_id()
        name = (f"pf-{owner[:12]}-{self._container_name_tag()}-"
                f"{uuid.uuid4().hex[:8]}")
        image = self._container_image()
        # Only a MITM session maps the vendor host onto the in-container
        # proxy. A managed MCP session resolves it normally.
        host_redirect = (
            ["--add-host", f"{upstream_host or 'api.anthropic.com'}:127.0.0.1"]
            if intercept else [])
        placement = (relay_runtime.run_args() if relay_runtime is not None
                     else apparmor_security_opts(image))
        run_args = [
            "-d", "--rm", "--name", name, "--init",
            *pawflow_container_labels(self._container_kind()),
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
            raise RuntimeError(f"Failed to spawn CC interactive container: {result.stderr[:500]}")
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
            raise RuntimeError(f"Failed to prepare CC interactive runtime dir: {mkdir.stderr[:300]}")
        for src, dst in files:
            if not src.exists():
                continue
            cp = _docker(  # nosec B603
                docker_cmd() + ["cp", str(src), f"{name}:{dst}"],
                capture_output=True, text=True, timeout=15)
            if cp.returncode != 0:
                raise RuntimeError(f"Failed to copy {src.name} into CC interactive container: {cp.stderr[:300]}")
        if pkg_dir.is_dir():
            cp = _docker(  # nosec B603
                docker_cmd() + ["cp", str(pkg_dir), f"{name}:/opt/pawflow/pawflow_relay"],
                capture_output=True, text=True, timeout=30)
            if cp.returncode != 0:
                raise RuntimeError(f"Failed to copy pawflow_relay into CC interactive container: {cp.stderr[:300]}")

    def _install_ca(self, name: str, container_workdir: str) -> None:
        ca_path = f"{container_workdir}/.pawflow_cci/certs/pawflow-ca.crt"
        cmd = (
            f"cp {shlex.quote(ca_path)} /usr/local/share/ca-certificates/pawflow-cci.crt && "
            "update-ca-certificates"
        )
        r = _docker(docker_cmd() + ["exec", "--user", "root", name, "bash", "-lc", cmd],  # nosec B603
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to install CC interactive CA: {r.stderr[:300]}")

    def _start_proxy(self, *, name: str, container_workdir: str,
                     session_token: str, event_url: str, event_token: str,
                     internal_token: str, upstream_host: str = "api.anthropic.com",
                     upstream_port: int = 443, upstream_scheme: str = "https",
                     listen_port: int = 443, egress_proxy: str = "") -> None:
        # With egress the upstream name is resolved by the relay, never here.
        ips = ([] if egress_proxy
               else self._resolve_upstream_ips(upstream_host, upstream_port))
        upstream_scheme = "http" if str(upstream_scheme).lower() in {"http", "ws"} else "https"
        env = [
            "-e", f"PAWFLOW_CCI_SESSION_TOKEN={session_token}",
            "-e", f"PAWFLOW_CCI_EVENT_URL={event_url}",
            "-e", f"PAWFLOW_CCI_EVENT_TOKEN={event_token}",
            "-e", f"PAWFLOW_INTERNAL_TOKEN={internal_token}",
            "-e", f"PAWFLOW_ANTHROPIC_UPSTREAM_HOST={upstream_host or 'api.anthropic.com'}",
            "-e", f"PAWFLOW_ANTHROPIC_UPSTREAM_PORT={int(upstream_port or 443)}",
            "-e", f"PAWFLOW_ANTHROPIC_UPSTREAM_SCHEME={upstream_scheme}",
            "-e", f"PAWFLOW_ANTHROPIC_UPSTREAM_IPS={','.join(ips)}",
            "-e", f"PAWFLOW_CCI_PROXY_PORT={int(listen_port or 443)}",
            "-e", f"PAWFLOW_CCI_LEAF_CERT={container_workdir}/.pawflow_cci/certs/api-anthropic.crt",
            "-e", f"PAWFLOW_CCI_LEAF_KEY={container_workdir}/.pawflow_cci/certs/api-anthropic.key",
            "-e", f"PAWFLOW_CCI_PROXY_LOG={CCI_PROXY_LOG}",
        ]
        if egress_proxy:
            env += ["-e", f"PAWFLOW_EGRESS_PROXY={egress_proxy}"]
        for key in (
            "PAWFLOW_CCI_PROXY_WIRE_LOG",
            "PAWFLOW_CCI_PROXY_WIRE_LOG_ALL",
            "PAWFLOW_CCI_PROXY_WIRE_LOG_PATHS",
            "PAWFLOW_CCI_PROXY_LOG_MAX_BYTES",
            "PAWFLOW_CCI_PROXY_LOG_CHECK_SECONDS",
        ):
            value = os.environ.get(key)
            if value:
                env += ["-e", f"{key}={value}"]
        r = _docker(  # nosec B603
            docker_cmd() + ["exec", "-d", "--user", "root", *env, name,
                            "bash", "-lc",
                            "exec python3 /opt/pawflow/cc_interactive_proxy.py "
                            f">> {shlex.quote(CCI_PROXY_LOG)} 2>&1"],
            capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to start CC interactive proxy: {r.stderr[:300]}")

    def _write_hook_settings(
            self, workdir: str, anthropic_api_key: str = "") -> None:
        hooks = {}
        # Observation hooks connect to the event service over a fresh TLS
        # WebSocket. Five seconds was not enough under server load: a Stop
        # hook was killed before the service accepted it (2026-09-23), the
        # turn never ended and the agent stayed in Active Agents. The hook's
        # own delivery deadline stays below this timeout.
        handler = {
            "type": "command",
            "command": "python3",
            "args": ["/opt/pawflow/cc_interactive_hook.py"],
            "timeout": OBSERVATION_HOOK_TIMEOUT_SECONDS,
        }
        for event_name in ("UserPromptSubmit", "Stop", "StopFailure", "PreCompact", "PostCompact", "SessionEnd"):
            hooks[event_name] = [{"hooks": [handler]}]
        for event_name in ("PreToolUse", "PermissionRequest"):
            question_handler = {**handler, "timeout": 3600,
                                "args": [*handler["args"], "--event", event_name]}
            entry = {"hooks": [question_handler]}
            if event_name == "PreToolUse":
                entry["matcher"] = "AskUserQuestion"
            hooks[event_name] = [entry]
        settings_path = Path(workdir) / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings = self._read_json(settings_path)
        self._deny_builtin_tools(settings)
        env = settings.get("env")
        if not isinstance(env, dict):
            env = {}
        # Claude Code recognizes these env toggles in their documented string forms.
        env.update({
            "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false",
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
        })
        settings.update({
            "hooks": hooks,
            "enableAllProjectMcpServers": True,
            "enabledMcpjsonServers": ["pawflow"],
            "env": env,
        })
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

        root_settings_path = Path(workdir) / "settings.json"
        root_settings = self._read_json(root_settings_path)
        # PawFlow owns compaction of interactive sessions. Claude Code
        # 2.1.299+ also compacts on its own a 200K+ token conversation left
        # idle for about 54 minutes (an agent waiting on a scheduled
        # continuation); turn that off.
        root_settings.update({
            "theme": root_settings.get("theme") or "dark",
            "skipDangerousModePermissionPrompt": True,
            "idleCompaction": False,
        })
        root_settings_path.write_text(json.dumps(root_settings, indent=2) + "\n", encoding="utf-8")

        claude_json_path = Path(workdir) / ".claude.json"
        claude_json = self._read_json(claude_json_path)
        claude_json.update({
            "theme": claude_json.get("theme") or "dark",
            "hasCompletedOnboarding": True,
        })
        # Claude Code 2.1.x gates a custom ANTHROPIC_API_KEY behind an
        # interactive consent prompt. Its own config panel identifies keys by
        # the stripped last 20 characters, never by the full secret. Preapprove
        # that same identifier so API-key-backed providers cannot strand a cold
        # PawFlow turn waiting for a human in tmux.
        api_key_suffix = str(anthropic_api_key or "").strip()[-20:]
        if api_key_suffix:
            responses = claude_json.get("customApiKeyResponses")
            if not isinstance(responses, dict):
                responses = {}
            approved = responses.get("approved")
            rejected = responses.get("rejected")
            if not isinstance(approved, list):
                approved = []
            if not isinstance(rejected, list):
                rejected = []
            approved = [
                str(item) for item in approved if str(item) != api_key_suffix]
            approved.append(api_key_suffix)
            rejected = [
                str(item) for item in rejected if str(item) != api_key_suffix]
            claude_json["customApiKeyResponses"] = {
                "approved": approved,
                "rejected": rejected,
            }
        project_key = self._container_workdir("", "", "")
        try:
            rel = Path(workdir).relative_to(_paths.CLAUDE_SESSIONS_DIR)
            rel_parts = rel.as_posix().split("/")
            if len(rel_parts) >= 3:
                project_key = "/cc_sessions/" + "/".join(rel_parts[1:])
        except Exception:
            project_key = ""
        if project_key:
            claude_json.setdefault("projects", {}).setdefault(
                project_key, {})["hasTrustDialogAccepted"] = True
        claude_json_path.write_text(json.dumps(claude_json, indent=2) + "\n", encoding="utf-8")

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

    def _deny_builtin_tools(self, settings: dict) -> None:
        permissions = settings.get("permissions")
        if not isinstance(permissions, dict):
            permissions = {}
        disallowed = [
            item.strip() for item in self._disallowed_builtin_tools.split(",")
            if item.strip()
        ]
        disallowed_set = set(disallowed)
        allow = permissions.get("allow")
        if isinstance(allow, list):
            permissions["allow"] = [item for item in allow if item not in disallowed_set]
        deny = permissions.get("deny")
        if not isinstance(deny, list):
            deny = []
        # Remove the exact rule PawFlow wrote before native input was supported.
        deny = [item for item in deny if item != "AskUserQuestion"]
        for tool_name in disallowed:
            if tool_name not in deny:
                deny.append(tool_name)
        permissions["deny"] = deny
        settings["permissions"] = permissions

    def _start_claude_tmux(self, *, name: str, container_workdir: str,
                           mcp_path: str, model: str, effort: str = "",
                           ca_path: str = "",
                           session_token: str, event_url: str,
                           event_token: str, internal_token: str,
                           anthropic_base_url: str = "",
                           anthropic_api_key: str = "",
                           cli_environment: str = "",
                           hook_client: str = "") -> None:
        parts = container_workdir.lstrip("/").split("/")
        if len(parts) < 3 or parts[0] != "cc_sessions_host":
            raise ValueError(
                f"container_workdir must look like /cc_sessions_host/<user>/<conv>/...; "
                f"got {container_workdir!r}")
        user_slot = "/cc_sessions_host/" + parts[1]
        ns_workdir = "/cc_sessions/" + "/".join(parts[2:])
        args = [
            "claude",
            # Interactive sessions are append-only while the tmux/container is
            # live. A cold start must always create a fresh Claude Code session
            # and receive PawFlow's initial context file; never pass --resume.
            "--dangerously-skip-permissions",
            "--verbose",
            "--thinking-display", "summarized",
            "--strict-mcp-config",
            "--mcp-config", mcp_path,
            "--max-turns", "1000",
        ]
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        args.extend(["--disallowedTools", self._disallowed_builtin_tools])
        quoted = " ".join(shlex.quote(a) for a in args)
        drop_privs = (f"setpriv --reuid={self.run_uid} --regid={self.run_gid} "
                      "--clear-groups --")
        chown_step = f"chown -R {self.run_uid}:{self.run_gid} tasks projects"
        from core.cli_runtime.registry import backend_for
        if backend_for(name) is not None:
            # A relay-hosted session view (FUSE, served by PawFlow) has no
            # ownership to change: every op runs as the server's uid.
            chown_step = f"({chown_step} 2>/dev/null || true)"
        endpoint_env = (
            f"ANTHROPIC_BASE_URL={shlex.quote(anthropic_base_url)} "
            if anthropic_base_url else "")
        # API-key mode: _setup_credentials writes no .credentials.json, so the
        # key must reach Claude Code through the env (like the -p path does via
        # _claude_code_env). Independent of endpoint_env: the key is needed even
        # when anthropic_base_url is empty (default api.anthropic.com, reached
        # via --add-host -> the in-container proxy).
        api_key_env = (
            f"ANTHROPIC_API_KEY={shlex.quote(anthropic_api_key)} "
            if anthropic_api_key else "")
        # Interception trust only exists for a MITM session. A managed MCP
        # session gets neither the extra CA nor the system cert store switch,
        # so the CLI verifies its vendor endpoint exactly as it would outside
        # PawFlow.
        cert_env = (
            f"NODE_EXTRA_CA_CERTS={shlex.quote(ca_path.replace(container_workdir, ns_workdir, 1))} "
            if ca_path else "")
        cert_store_env = "CLAUDE_CODE_CERT_STORE=system " if ca_path else ""
        hook_client_env = (
            f"PAWFLOW_CCI_HOOK_CLIENT={shlex.quote(hook_client)} "
            if hook_client else "")
        shell = (
            "mkdir -p /cc_sessions && "
            f"mount --bind {shlex.quote(user_slot)} /cc_sessions && "
            f"cd {shlex.quote(ns_workdir)} && "
            # The server provisions the workdir host-side under its own uid
            # with 755 dirs. We run the CLI as that SAME uid (run_uid =
            # PAWFLOW_RUN_UID), so pre-create the CLI-written subtrees (task
            # store, transcripts/memory under projects/) and chown them to
            # run_uid. Sharing one uid lets both the CLI and server-side tools
            # (the memory-skill `write` via the combined-fs) write here without
            # an EACCES across the uid boundary.
            f"mkdir -p tasks projects && {chown_step} && ("
            f"{drop_privs} tmux kill-session -t pawflow 2>/dev/null || true; "
            f"{drop_privs} tmux new-session -d -s pawflow -x 220 -y 50 "
            f"'env {cli_environment + ' ' if cli_environment else ''}"
            f"HOME={shlex.quote(ns_workdir)} USER=pawflow "
            f"CLAUDE_CONFIG_DIR={shlex.quote(ns_workdir)} "
            f"{cert_env}"
            f"{hook_client_env}"
            f"PAWFLOW_CCI_SESSION_TOKEN={shlex.quote(session_token)} "
            f"PAWFLOW_CCI_EVENT_URL={shlex.quote(event_url)} "
            f"PAWFLOW_CCI_EVENT_TOKEN={shlex.quote(event_token)} "
            f"PAWFLOW_INTERNAL_TOKEN={shlex.quote(internal_token)} "
            f"PAWFLOW_CCI_INJECTED_PROMPTS={shlex.quote(ns_workdir + '/.pawflow_cci/injected_prompts.jsonl')} "
            f"{endpoint_env}"
            f"{api_key_env}"
            f"{cert_store_env}TERM=xterm-256color "
            f"{quoted}'; "
            # Pin the window size so a webchat tmux viewer attaching/detaching
            # never resizes Claude Code's terminal. tmux otherwise resizes the
            # window to the attached client (measured: 20x6 detached -> 320x86
            # when the viewer opens), and that SIGWINCH reflows the Ink TUI
            # mid-turn, corrupting the in-flight capture (garbled/spliced text,
            # phantom empty rows, stuck-active). With window-size manual the
            # viewer is a passive, letterboxed view of the fixed pane.
            f"{drop_privs} tmux set-window-option -t pawflow window-size manual 2>/dev/null || true; "
            f"{drop_privs} tmux set-window-option -t pawflow aggressive-resize off 2>/dev/null || true)"
        )
        r = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", "root", name,
                            "setsid", "--wait", "unshare", "-m",
                            "--propagation", "unchanged", "--",
                            "bash", "-lc", shell],
            capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to start Claude tmux: {r.stderr[:500]}")
        probe = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", self._user_spec(), name,
                            "tmux", "has-session", "-t", "pawflow"],
            capture_output=True, text=True, timeout=10)
        if probe.returncode != 0:
            raise RuntimeError(
                "Claude tmux session exited during startup: "
                f"{(probe.stderr or probe.stdout or '').strip()[:500]}")

    @staticmethod
    def _resolve_upstream_ips(host: str = "api.anthropic.com", port: int = 443) -> list[str]:
        infos = socket.getaddrinfo(host or "api.anthropic.com", int(port or 443), type=socket.SOCK_STREAM)
        seen = []
        for info in infos:
            ip = info[4][0]
            if ip not in seen and ip != "127.0.0.1":
                seen.append(ip)
        return seen

    @staticmethod
    def _is_alive(name: str) -> bool:
        """Whether the container runs. A probe that cannot answer is NOT death.

        `docker inspect` times out under load (twenty CLI containers plus a
        game engine on the host). Reading that as "stopped" made callers drop
        a live container from the pool without killing it: its CLI kept
        running, its event session stayed registered, the webchat lost the
        tmux ("No live interactive tmux session") and the next orphan capture
        on it held Active Agents for hours. Only a definitive answer --
        inspect succeeded and says not running, or the container is gone --
        is death.
        """
        try:
            result = _docker(  # nosec B603
                docker_cmd() + ["inspect", "-f", "{{.State.Running}}", name],
                capture_output=True, text=True, timeout=5)
        except Exception:
            logger.warning("[cci-live] docker inspect %s did not answer; "
                           "treating the container as alive", name)
            return True
        if result.returncode == 0:
            return result.stdout.strip() == "true"
        if "no such" in (result.stderr or "").lower():
            return False
        logger.warning("[cci-live] docker inspect %s failed (%s); treating "
                       "the container as alive", name,
                       (result.stderr or "").strip()[:200])
        return True

    def session_is_live(self, name: str) -> bool:
        """Whether the interactive session can still complete a turn.

        True only while the container runs AND its ``pawflow`` tmux session
        exists. Used as the turn coordinator's mid-turn liveness probe: a
        tmux server that crashes mid-turn takes the CLI down with it, so no
        Stop hook, proxy event or error ever arrives on its own — without
        this probe the coordinator waits forever and every queued message
        stays stuck behind a turn that can never end.
        """
        return self._is_alive(name) and self._tmux_is_alive(name)

    def _tmux_is_alive(self, name: str) -> bool:
        """Return whether the interactive ``pawflow`` tmux session exists.

        The container can remain healthy after Ctrl-C terminates the CLI and
        its tmux server. Container liveness alone must therefore never qualify
        an interactive session for reuse.

        `tmux has-session` answers 0 (exists) or 1 (no session / no server).
        Anything else -- a docker exec that timed out or failed on the daemon
        side -- is not an answer, and reading it as "dead" killed live
        sessions mid-work.
        """
        try:
            result = _docker(  # nosec B603
                docker_cmd() + ["exec", "--user", self._user_spec(), name,
                                "tmux", "has-session", "-t", "pawflow"],
                capture_output=True, text=True, timeout=5)
        except Exception:
            logger.warning("[cci-live] tmux probe in %s did not answer; "
                           "treating the session as alive", name)
            return True
        if result.returncode in (0, 1):
            return result.returncode == 0
        logger.warning("[cci-live] tmux probe in %s failed (exit %s: %s); "
                       "treating the session as alive", name,
                       result.returncode, (result.stderr or "").strip()[:200])
        return True
