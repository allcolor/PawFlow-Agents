"""Hosted MCP agents: PawFlow-owned containers running an MCP client.

A hosted agent is an ``external_mcp`` agent whose client (Claude Code, Codex,
Agy, OpenCode, JCode, Pi, Hermes) runs here instead of on the user's machine.
The container receives exactly what the local installer would produce for one
client (``scripts/install-mcp-client.py`` run non-interactively inside it) and
starts the client in the tmux session ``pawflow`` through the session
launcher. From there the published-conversation contract is unchanged: the
bridge claims the CLI lease, registers its terminal, and PawFlow injects
prompts into it.

One container per (user, conversation, agent). Client homes (logins) live in
the host work directory, so they survive Stop/Start and container loss.
Containers are reaped with the server (``org.pawflow.spawned`` label); the
set of agents the user left running is persisted and restarted on boot by
``resume_all``.

See ``docs/HOSTED_MCP_AGENTS_PLAN.md``.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404 - Docker process control is this module's job.
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import core.paths as _paths
from core.hosted_mcp_spec import hosted_mcp_client

logger = logging.getLogger(__name__)

HOSTED_KEY_LABEL = "hosted"
TMUX_SESSION = "pawflow"
CONTAINER_ROOT = "/pawflow-hosted"
INSTALL_NAME = "pawflow"
DEFAULT_IMAGE = "pawflow-claude-code:latest"
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_WORKSPACE_TARGET = re.compile(r":/workspace(?::[a-z,]+)?$")

# Client args that select a model, for the clients that take one.
_MODEL_ARGS = {"cc": "--model", "codex": "-m"}

SessionKey = Tuple[str, str, str]


class HostedMcpError(RuntimeError):
    """A hosted agent cannot be started; the message is user-facing."""


@dataclass
class HostedMcpSession:
    key: SessionKey
    name: str
    server_id: str
    client: str
    service_id: str
    key_id: str
    workdir: str
    started_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)

    @property
    def user_id(self) -> str:
        return self.key[0]

    @property
    def conversation_id(self) -> str:
        return self.key[1]

    @property
    def agent_name(self) -> str:
        return self.key[2]


def _safe(value: str) -> str:
    return (value or "").replace(":", "_").replace("/", "_").replace("\\", "_")


_TOOL_FILES: Optional[Tuple[str, ...]] = None


def installer_tool_files() -> Tuple[str, ...]:
    """The relay tool files the standalone installer bundle ships."""
    global _TOOL_FILES
    if _TOOL_FILES is None:
        path = _PROJECT_ROOT / "scripts" / "build-mcp-client-installer.py"
        spec = importlib.util.spec_from_file_location(
            "_pawflow_mcp_installer_build", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TOOL_FILES = tuple(module.TOOL_FILES)
    return _TOOL_FILES


def stage_bundle(target: Path) -> Path:
    """Write the installer bundle layout (install.py, runtime/...) to target."""
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    scripts = _PROJECT_ROOT / "scripts"
    for source, name in (("install-mcp-client.py", "install.py"),
                         ("mcp-client-launcher.py", "launcher.py"),
                         ("mcp-session-launcher.py", "client.py"),
                         ("mcp-client-hook.py", "hook.py")):
        shutil.copy2(scripts / source, target / name)
    runtime = target / "runtime"
    shutil.copytree(
        _PROJECT_ROOT / "pawflow_relay", runtime / "pawflow_relay",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    tools = runtime / "tools"
    tools.mkdir(parents=True)
    for name in installer_tool_files():
        shutil.copy2(_PROJECT_ROOT / "tools" / name, tools / name)
    return target


def bridge_base_url() -> str:
    """PawFlow's main listener as reached from a container.

    The hop stays on the Docker host network; a TLS listener presents its
    own certificate there, so the bridge runs with PAWFLOW_RELAY_INSECURE=1
    (the same rule as the relay-proxy URLs of CLI containers). The
    publication key is the credential, not TLS.
    """
    from core.docker_utils import get_host_ip
    from core.llm_egress import _listener_port
    from services import http_listener_service as _hl_mod
    port = _listener_port()
    listener = (getattr(_hl_mod, "_instances", None) or {}).get(port)
    scheme = "https" if getattr(listener, "_default_ssl_ctx", None) else "http"
    return f"{scheme}://{get_host_ip()}:{port}"


class HostedMcpPool:
    """Hosted MCP client containers keyed by user/conversation/agent."""

    _instance: Optional["HostedMcpPool"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "HostedMcpPool":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: Dict[SessionKey, HostedMcpSession] = {}
        self._starting: set = set()
        self._errors: Dict[SessionKey, str] = {}
        self.run_uid = self._numeric_env("PAWFLOW_RUN_UID", "1000")
        self.run_gid = self._numeric_env("PAWFLOW_RUN_GID", "1000")

    # -- identity / paths -------------------------------------------------

    @staticmethod
    def _numeric_env(name: str, default: str) -> str:
        value = os.environ.get(name, default).strip()
        return value if value.isdigit() else default

    def _user_spec(self) -> str:
        """`<uid>:<gid>` for `docker exec --user` (the terminal viewer too)."""
        return f"{self.run_uid}:{self.run_gid}"

    @staticmethod
    def _base_dir() -> Path:
        return _paths.RUNTIME_DIR / "sessions" / "hosted-mcp"

    @classmethod
    def _workdir(cls, key: SessionKey) -> Path:
        """Under the agent's CLI session slot, so a relay-hosted container
        sees it through its session view (docs/RELAY_CLI_EXECUTION_PLAN.md)."""
        user_id, conversation_id, agent_name = key
        path = (_paths.CLAUDE_SESSIONS_DIR / _safe(user_id)
                / _safe(conversation_id) / agent_name / ".hosted-mcp")
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _key(user_id: str, conversation_id: str, agent_name: str) -> SessionKey:
        if not user_id or not conversation_id or not agent_name:
            raise ValueError(
                "user_id, conversation_id and agent_name are required")
        return (user_id, conversation_id, agent_name)

    # -- docker -----------------------------------------------------------

    @staticmethod
    def _docker(args: List[str], *, timeout: int = 30,
                env: Optional[Dict[str, str]] = None
                ) -> subprocess.CompletedProcess:
        """Docker on the server, or on the relay host of a relay-hosted
        container (core/cli_runtime/registry)."""
        from core.cli_runtime.registry import docker_run
        from core.docker_utils import docker_cmd
        return docker_run(
            list(args),
            lambda a, **kw: subprocess.run(  # nosec B603
                docker_cmd() + a, capture_output=True, **kw),
            timeout=timeout, env=env, text=True)

    def _is_alive(self, name: str) -> bool:
        """Container running AND its tmux session present.

        A probe that does not answer is not death (same rule as the CCI
        pool): only a definitive answer removes a session.
        """
        try:
            inspect = self._docker(
                ["inspect", "-f", "{{.State.Running}}", name], timeout=5)
        except Exception:
            return True
        if inspect.returncode != 0:
            return "no such" not in (inspect.stderr or "").lower()
        if inspect.stdout.strip() != "true":
            return False
        try:
            probe = self._docker(
                ["exec", "--user", self._user_spec(), name,
                 "tmux", "has-session", "-t", TMUX_SESSION], timeout=5)
        except Exception:
            return True
        return probe.returncode != 1

    # -- configuration ----------------------------------------------------

    @staticmethod
    def resolve_launch(user_id: str, conversation_id: str,
                       agent_name: str) -> Dict[str, Any]:
        """The agent's hosted service: id, provider, client key and config."""
        from core.conv_agent_config import get_agent_config
        from core.service_registry import ServiceRegistry
        service_id = str(get_agent_config(
            conversation_id, agent_name).get("llm_service") or "")
        if not service_id:
            raise HostedMcpError(
                f"agent '{agent_name}' has no hosted MCP service")
        sdef = ServiceRegistry.get_instance().resolve_definition(
            service_id, user_id=user_id, conv_id=conversation_id)
        if sdef is None:
            raise HostedMcpError(f"service '{service_id}' not found")
        config = dict(getattr(sdef, "config", {}) or {})
        provider = str(config.get("provider") or "")
        try:
            client = hosted_mcp_client(provider)
        except ValueError:
            raise HostedMcpError(
                f"service '{service_id}' ({provider or 'no provider'}) is "
                "not a hosted MCP service") from None
        return {"service_id": service_id, "provider": provider,
                "client": client, "config": config}

    @staticmethod
    def _ensure_publication(owner: str, conversation_id: str,
                            agent_name: str) -> Dict[str, Any]:
        from core.conv_agent_config import set_agent_config
        from core.mcp_server_store import MCPServerStore
        from services.mcp_server_endpoint import ensure_mcp_routes
        store = MCPServerStore.instance()
        server = store.get_for_conversation(conversation_id, agent_name)
        if server is None:
            server = store.configure(owner, conversation_id, agent_name,
                                     label=agent_name, enabled=True)
        elif not server.get("enabled"):
            store.set_enabled(server["server_id"], True)
            server = store.get(server["server_id"]) or server
        set_agent_config(conversation_id, agent_name,
                         {"runtime_kind": "external_mcp"})
        ensure_mcp_routes()
        return server

    @staticmethod
    def _lease_is_hosted(registration: Dict[str, Any]) -> bool:
        """Whether the publication's CLI lease belongs to a hosted container.

        A hosted client always registers the tmux target ``pawflow:0.0``; a
        local client's launcher derives ``pawflow-mcp-<client>-<hash>``.
        """
        return (registration.get("terminal_kind") == "tmux"
                and registration.get("terminal_target")
                == f"{TMUX_SESSION}:0.0")

    @classmethod
    def _check_lease_free(cls, server_id: str) -> None:
        from core.mcp_server_store import (
            CLIENT_LEASE_TTL_SECONDS, MCPServerStore)
        reg = MCPServerStore.instance().get_terminal_registration(server_id)
        active = str(reg.get("active_client_id") or "")
        fresh = (float(reg.get("client_heartbeat_at") or 0)
                 > time.time() - CLIENT_LEASE_TTL_SECONDS)
        if active and fresh and not cls._lease_is_hosted(reg):
            raise HostedMcpError(
                "another MCP client is connected to this agent's "
                "publication; stop it before starting the hosted client")

    @staticmethod
    def _rotate_key(server_id: str) -> Tuple[str, str]:
        from core.mcp_server_store import MCPServerStore
        store = MCPServerStore.instance()
        for key in store.list_keys(server_id):
            if key.get("label") == HOSTED_KEY_LABEL:
                store.revoke_key(server_id, key["key_id"])
        raw, meta = store.create_key(server_id, label=HOSTED_KEY_LABEL)
        return raw, meta["key_id"]

    @staticmethod
    def _launch_env(launch: Dict[str, Any], user_id: str,
                    conversation_id: str) -> Dict[str, str]:
        """Client environment: service cli_environment + egress + runtime."""
        from core.cli_process_config import merge_cli_environment
        from core.llm_egress import container_proxy_env, settings_for_service
        settings = settings_for_service(
            launch["service_id"], user_id=user_id,
            conversation_id=conversation_id)
        managed = dict(container_proxy_env(user_id, conversation_id, settings))
        managed.update({
            "HOME": f"{CONTAINER_ROOT}/home",
            "USER": "pawflow",
            "TERM": "xterm-256color",
            "PAWFLOW_RELAY_INSECURE": "1",
        })
        return merge_cli_environment(
            SimpleNamespace(_config_ref=launch["config"]), managed,
            user_id, conversation_id)

    # -- lifecycle --------------------------------------------------------

    def start(self, user_id: str, conversation_id: str,
              agent_name: str) -> HostedMcpSession:
        """Start (or return) the agent's hosted client. Blocking."""
        key = self._key(user_id, conversation_id, agent_name)
        with self._lock:
            existing = self._sessions.get(key)
        if existing and self._is_alive(existing.name):
            existing.last_used = time.time()
            return existing
        with self._lock:
            if key in self._starting:
                raise HostedMcpError("the hosted client is already starting")
            self._starting.add(key)
            self._errors.pop(key, None)
        stale = None
        try:
            with self._lock:
                stale = self._sessions.pop(key, None)
            if stale is not None:
                self._teardown(stale)
            session = self._start_new(key)
            with self._lock:
                self._sessions[key] = session
            self._remember_running(key, True)
            return session
        except Exception as exc:
            with self._lock:
                self._errors[key] = str(exc)[:500]
            raise
        finally:
            with self._lock:
                self._starting.discard(key)

    def start_async(self, user_id: str, conversation_id: str,
                    agent_name: str) -> None:
        """Start in a background thread; progress is read with status()."""
        key = self._key(user_id, conversation_id, agent_name)
        with self._lock:
            if key in self._starting:
                return

        def _run():
            try:
                self.start(*key)
            except Exception:
                logger.warning("[hosted-mcp] start failed for %s/%s",
                               conversation_id[:8], agent_name, exc_info=True)

        threading.Thread(target=_run, daemon=True,
                         name=f"hosted-mcp-start-{agent_name}").start()

    def _start_new(self, key: SessionKey) -> HostedMcpSession:
        user_id, conversation_id, agent_name = key
        from core.conversation_store import ConversationStore
        owner = str(ConversationStore.instance().resolve_owner(
            conversation_id) or "")
        if not owner:
            raise HostedMcpError("conversation owner not found")
        launch = self.resolve_launch(user_id, conversation_id, agent_name)
        server = self._ensure_publication(owner, conversation_id, agent_name)
        server_id = server["server_id"]
        self._check_lease_free(server_id)
        from core.cli_runtime.relay_runtime import resolve_relay_runtime
        relay_rt = resolve_relay_runtime(
            launch["config"].get, user_id=user_id,
            conversation_id=conversation_id, agent_name=agent_name)
        if relay_rt is not None:
            relay_rt.prepare()
        workdir = self._workdir(key)
        for sub in ("home", "workdir"):
            (workdir / sub).mkdir(exist_ok=True)
        stage_bundle(workdir / "bundle")
        raw_key, key_id = self._rotate_key(server_id)
        name = ""
        try:
            name, relay_dir = self._spawn(key, launch, workdir, relay_rt)
            self._install(name, launch, relay_dir, server_id, raw_key, relay_rt)
            self._launch_client(name, launch, user_id, conversation_id, relay_rt)
        except Exception:
            from core.mcp_server_store import MCPServerStore
            MCPServerStore.instance().revoke_key(server_id, key_id)
            if name:
                self._docker(["rm", "-f", name], timeout=15)
            raise
        logger.info("[hosted-mcp] started %s for %s/%s (%s)", name,
                    conversation_id[:8], agent_name, launch["client"])
        return HostedMcpSession(
            key=key, name=name, server_id=server_id, client=launch["client"],
            service_id=launch["service_id"], key_id=key_id,
            workdir=str(workdir))

    def _spawn(self, key: SessionKey, launch: Dict[str, Any],
               workdir: Path, relay_rt=None) -> Tuple[str, str]:
        from core.cli_workspace_mounts import build_cli_workspace_mount_args
        from core.docker_utils import (
            get_server_id, pawflow_container_labels, to_host_path,
            translate_path)
        user_id, conversation_id, agent_name = key
        config = launch["config"]
        if relay_rt is not None:
            # Nothing is mounted from the server: the work dir is reached
            # through the container's own session view (linked below).
            mounts: List[str] = []
            relay_dir = f"{CONTAINER_ROOT}/workdir"
        else:
            host_dir = translate_path(to_host_path(str(workdir.resolve())))
            mounts = ["-v", f"{host_dir}:{CONTAINER_ROOT}"]
            workspace = build_cli_workspace_mount_args(
                conversation_id, agent_name, user_id=user_id)
            mounts += workspace
            relay_dir = ("/workspace" if any(
                isinstance(arg, str) and _WORKSPACE_TARGET.search(arg)
                for arg in workspace) else f"{CONTAINER_ROOT}/workdir")
        limits: List[str] = []
        cpus = str(config.get("docker_cpu_limit") or "").strip()
        memory = str(config.get("docker_memory_limit") or "").strip()
        if cpus:
            limits += ["--cpus", cpus]
        if memory:
            limits += ["--memory", memory]
        image = (str(config.get("docker_image") or "").strip()
                 or os.environ.get("PAWFLOW_CLAUDE_CODE_IMAGE", DEFAULT_IMAGE))
        name = f"pf-{get_server_id()[:12]}-hmcp-{uuid.uuid4().hex[:8]}"
        placement = relay_rt.run_args() if relay_rt is not None else []
        if relay_rt is not None:
            from core.cli_runtime import registry
            registry.bind(name, relay_rt.backend, on_release=relay_rt.release)
        result = self._docker([
            "run", "-d", "--rm", "--name", name, "--init",
            *pawflow_container_labels("hosted-mcp"),
            *mounts,
            "--add-host", "host.docker.internal:host-gateway",
            *placement,
            *limits,
            "--shm-size", "512m",
            # nosec B108 - Docker tmpfs mount target inside the container.
            "--tmpfs", "/tmp:rw,nosuid,size=512m",  # nosec B108
            "--user", "root",
            "--entrypoint", "/usr/bin/sleep",
            image, "infinity",
        ])
        if result.returncode != 0:
            if relay_rt is not None:
                from core.cli_runtime import registry
                registry.unbind(name)
            raise HostedMcpError(
                f"could not start the hosted container: "
                f"{(result.stderr or '').strip()[:400]}")
        if relay_rt is not None:
            try:
                self._prepare_relay_container(name, key, relay_rt)
            except Exception:
                self._docker(["rm", "-f", name], timeout=15)
                raise
            return name, relay_dir
        # The client runs as run_uid; the work dir may have been created by
        # another uid on the host.
        chown = self._docker(
            ["exec", "--user", "root", name, "chown", "-R",
             self._user_spec(), CONTAINER_ROOT], timeout=60)
        if chown.returncode != 0:
            self._docker(["rm", "-f", name], timeout=15)
            raise HostedMcpError(
                "could not prepare the hosted work directory: "
                f"{(chown.stderr or '').strip()[:400]}")
        return name, relay_dir

    def _prepare_relay_container(self, name: str, key: SessionKey,
                                 relay_rt) -> None:
        """Runtime files, session view and /pawflow-hosted on a relay host."""
        user_id, conversation_id, agent_name = key
        relay_rt.copy_in(name, [], packages=[
            (_PROJECT_ROOT / "pawflow_relay", "/opt/pawflow/pawflow_relay")])
        user_slot = f"/cc_sessions_host/{_safe(user_id)}"
        relay_rt.start_session_view(name, user_slot)
        target = (f"{user_slot}/{_safe(conversation_id)}/{agent_name}"
                  "/.hosted-mcp")
        linked = self._docker(
            ["exec", "--user", "root", name, "ln", "-sfn", target,
             CONTAINER_ROOT], timeout=30)
        if linked.returncode != 0:
            raise HostedMcpError(
                "could not link the hosted work directory: "
                f"{(linked.stderr or '').strip()[:400]}")

    def _install(self, name: str, launch: Dict[str, Any], relay_dir: str,
                 server_id: str, raw_key: str, relay_rt=None) -> None:
        """Run the standalone installer for one client inside the container.

        The key travels in the environment of the docker CLI and is named
        with a bare ``-e``, so it never appears on a command line.
        """
        config = launch["config"]
        base_url = bridge_base_url()
        if relay_rt is not None:
            base_url = relay_rt.runtime_url(base_url)
        args = [
            "exec", "--user", self._user_spec(),
            "-e", "PAWFLOW_MCP_API_KEY", "-e", f"HOME={CONTAINER_ROOT}/home",
            name, "python3", f"{CONTAINER_ROOT}/bundle/install.py",
            "--non-interactive", "--name", INSTALL_NAME,
            "--url", f"{base_url}/mcp/{server_id}",
            "--relay-dir", relay_dir, "--clients", launch["client"],
            "--install-dir", f"{CONTAINER_ROOT}/install",
        ]
        if _truthy(config.get("hosted_readonly")):
            args.append("--readonly")
        if _truthy(config.get("hosted_allow_exec")):
            args.append("--allow-exec")
        env = dict(os.environ)
        env["PAWFLOW_MCP_API_KEY"] = raw_key
        result = self._docker(args, timeout=120, env=env)
        if result.returncode != 0:
            raise HostedMcpError(
                "the MCP client installer failed in the hosted container: "
                f"{(result.stderr or result.stdout or '').strip()[:400]}")

    def _launch_client(self, name: str, launch: Dict[str, Any],
                       user_id: str, conversation_id: str,
                       relay_rt=None) -> None:
        client_env = self._launch_env(launch, user_id, conversation_id)
        if relay_rt is not None:
            client_env = {key: relay_rt.runtime_url(value)
                          for key, value in client_env.items()}
        env = dict(os.environ)
        env.update(client_env)
        passthrough: List[str] = []
        model = str(launch["config"].get("default_model") or "").strip()
        if model and launch["client"] in _MODEL_ARGS:
            passthrough = ["--", _MODEL_ARGS[launch["client"]], model]
        args = ["exec", "--user", self._user_spec()]
        for env_name in sorted(client_env):
            args += ["-e", env_name]
        args += [
            name, "python3", f"{CONTAINER_ROOT}/install/run-client.py",
            "--session",
            f"{CONTAINER_ROOT}/install/sessions/{INSTALL_NAME}/session.json",
            "--client", launch["client"], "--detach",
            "--tmux-session", TMUX_SESSION, *passthrough,
        ]
        result = self._docker(args, timeout=60, env=env)
        if result.returncode != 0:
            raise HostedMcpError(
                "the MCP client did not start in the hosted container: "
                f"{(result.stderr or result.stdout or '').strip()[:400]}")
        probe = self._docker(
            ["exec", "--user", self._user_spec(), name,
             "tmux", "has-session", "-t", TMUX_SESSION], timeout=10)
        if probe.returncode != 0:
            raise HostedMcpError(
                "the MCP client exited during startup (is it installed in "
                "the image?)")

    def stop(self, user_id: str, conversation_id: str,
             agent_name: str) -> bool:
        """Stop the hosted client. Returns whether one was running."""
        key = self._key(user_id, conversation_id, agent_name)
        with self._lock:
            session = self._sessions.pop(key, None)
            self._errors.pop(key, None)
        self._remember_running(key, False)
        if session is None:
            return False
        self._teardown(session)
        return True

    def _teardown(self, session: HostedMcpSession) -> None:
        """Release the hosted lease, revoke the hosted key, remove the box."""
        from core.mcp_server_store import MCPServerStore
        store = MCPServerStore.instance()
        try:
            reg = store.get_terminal_registration(session.server_id)
            client_id = str(reg.get("active_client_id") or "")
            if client_id and self._lease_is_hosted(reg):
                from services.mcp_server_endpoint import remove_mcp_relay
                server = store.get(session.server_id)
                if server:
                    remove_mcp_relay(server)
                store.release_client(session.server_id, client_id)
            store.revoke_key(session.server_id, session.key_id)
        except Exception:
            logger.warning("[hosted-mcp] lease/key cleanup failed for %s",
                           session.server_id, exc_info=True)
        try:
            self._docker(["rm", "-f", session.name], timeout=15)
        except Exception:
            logger.warning("[hosted-mcp] could not remove %s", session.name,
                           exc_info=True)

    # -- queries ----------------------------------------------------------

    def status(self, user_id: str, conversation_id: str,
               agent_name: str) -> Dict[str, Any]:
        """stopped | starting | running | ready | error, plus details.

        ``ready``: the client's bridge holds the publication lease and has
        registered its terminal. Whether the client itself is logged in is
        not observable generically; the terminal shows it.
        """
        key = self._key(user_id, conversation_id, agent_name)
        with self._lock:
            starting = key in self._starting
            session = self._sessions.get(key)
            error = self._errors.get(key, "")
        if starting:
            return {"state": "starting"}
        if session is None:
            return ({"state": "error", "error": error} if error
                    else {"state": "stopped"})
        if not self._is_alive(session.name):
            return {"state": "error", "client": session.client,
                    "error": "the hosted client is no longer running"}
        from core.mcp_server_store import (
            CLIENT_LEASE_TTL_SECONDS, MCPServerStore)
        reg = MCPServerStore.instance().get_terminal_registration(
            session.server_id)
        fresh = (float(reg.get("client_heartbeat_at") or 0)
                 > time.time() - CLIENT_LEASE_TTL_SECONDS)
        ready = bool(fresh and reg.get("active_client_id")
                     and self._lease_is_hosted(reg))
        return {"state": "ready" if ready else "running",
                "client": session.client, "container": session.name,
                "started_at": session.started_at}

    def find_session(self, user_id: str, conversation_id: str,
                     agent_name: str, service_id: str = ""
                     ) -> Optional[HostedMcpSession]:
        """Live session for the terminal viewer (CCI pool interface)."""
        with self._lock:
            session = self._sessions.get((user_id, conversation_id, agent_name))
        if session is None or (service_id and session.service_id != service_id):
            return None
        return session if self._is_alive(session.name) else None

    def list_sessions(self, user_id: str, conversation_id: str,
                      service_id: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            sessions = [s for s in self._sessions.values()
                        if s.user_id == user_id
                        and s.conversation_id == conversation_id
                        and (not service_id or s.service_id == service_id)]
        return [{
            "agent_name": s.agent_name, "provider": f"hosted_{s.client}",
            "service_id": s.service_id, "container": s.name,
            "last_used": s.last_used, "live": True,
        } for s in sessions]

    # -- persistence across server restarts -------------------------------

    @classmethod
    def _running_path(cls) -> Path:
        return cls._base_dir() / "running.json"

    def _read_running(self) -> List[List[str]]:
        try:
            data = json.loads(self._running_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [list(map(str, row)) for row in data
                if isinstance(row, list) and len(row) == 3]

    def _remember_running(self, key: SessionKey, running: bool) -> None:
        with self._lock:
            rows = [row for row in self._read_running() if tuple(row) != key]
            if running:
                rows.append(list(key))
            path = self._running_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".running-{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rows), encoding="utf-8")
            os.replace(tmp, path)

    def resume_all(self) -> int:
        """Restart, in the background, every agent left running."""
        rows = self._read_running()
        for user_id, conversation_id, agent_name in rows:
            self.start_async(user_id, conversation_id, agent_name)
        if rows:
            logger.info("[hosted-mcp] resuming %d hosted agent(s)", len(rows))
        return len(rows)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}
