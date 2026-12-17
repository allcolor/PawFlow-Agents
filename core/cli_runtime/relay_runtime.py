"""Start a CLI container on a relay host (docs/RELAY_CLI_EXECUTION_PLAN.md).

What a pool needs beyond the Docker backend when an LLM service sets
``cli_execution_relay``: the relay and its backend, the reverse tunnel
address containers use to reach PawFlow, a runtime token for the session
view, files copied in without any host path, PawFlow URLs rewritten to the
tunnel, and the in-container session mount.
"""

from __future__ import annotations

import base64
import io
import logging
import posixpath
import re
import tarfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Tuple

from core.cli_runtime.docker_backend import RelayDockerBackend, RelayRuntimeUnavailable

logger = logging.getLogger(__name__)

RUNTIME_HOST = "pawflow-runtime"
CONTAINER_RUNTIME_DIR = "/opt/pawflow"
FS_SENTINEL = "/run/pawflow-fs-ready"
_COPY_CHUNK = 96 * 1024
_FS_READY_TIMEOUT = 30.0


@dataclass
class RelayRuntime:
    relay_id: str
    relay: object
    backend: RelayDockerBackend
    user_id: str
    conversation_id: str
    agent_name: str
    runtime_id: str = ""
    token: str = ""
    tunnel_host: str = ""
    tunnel_port: int = 0
    # Session view the container mounts (runtime_token.VIEWS).
    view: str = "sessions"
    # Signed selector of the view's directories (digests), see the token.
    scope: str = ""

    # -- setup ------------------------------------------------------------

    def prepare(self) -> None:
        """Tunnel listener, runtime-fs route and runtime token."""
        from core.cli_runtime.runtime_token import mint_runtime_token
        from services.runtime_fs_endpoint import ensure_runtime_fs_route
        reply = self.relay._request("runtime_listen", ".",
                                    _retry_on_disconnect=False)
        if (not isinstance(reply, dict) or reply.get("ok") is False
                or not reply.get("host") or not reply.get("port")):
            raise RelayRuntimeUnavailable(
                f"execution relay '{self.relay_id}' could not open its runtime "
                f"tunnel: {(reply or {}).get('error') if isinstance(reply, dict) else reply}")
        self.tunnel_host = str(reply["host"])
        self.tunnel_port = int(reply["port"])
        # Later commands find their runtime from the bound backend
        # (core.cli_runtime.relay_stdio dials back through this tunnel).
        self.backend.runtime = self
        self.reap_orphans()
        ensure_runtime_fs_route()
        self.runtime_id = uuid.uuid4().hex
        self.token = mint_runtime_token(
            runtime_id=self.runtime_id, user_id=self.user_id,
            conv_id=self.conversation_id, agent_name=self.agent_name,
            relay_id=self.relay_id, view=self.view, scope=self.scope)

    def run_args(self) -> list:
        """Extra `docker run` flags of a relay-hosted CLI container."""
        return ["--add-host", f"{RUNTIME_HOST}:{self.tunnel_host}",
                "--device", "/dev/fuse",
                "--security-opt", "apparmor=unconfined"]

    def reap_orphans(self) -> int:
        """Remove this server's containers on the relay that no pool knows.

        The registry lives in the server process: after a server restart
        its relay-hosted containers keep running with nobody to drive or
        reap them (nothing PawFlow starts may outlive it).
        """
        from core.cli_runtime import registry
        from core.docker_utils import get_server_id
        listing = self.backend.run(
            ["ps", "-a", "--filter", "label=org.pawflow.spawned=1",
             "--filter", f"label=org.pawflow.server-id={get_server_id()}",
             "--format", "{{.Names}}"], timeout=30, text=True)
        removed = 0
        for name in (listing.stdout or "").split():
            if registry.backend_for(name) is None:
                self.backend.run(["rm", "-f", name], timeout=30, text=True)
                removed += 1
        if removed:
            logger.info("[relay-runtime] removed %d orphan container(s) on %s",
                        removed, self.relay_id)
        return removed

    # -- URLs -------------------------------------------------------------

    def runtime_url(self, url: str) -> str:
        """Point a container-facing PawFlow URL at the reverse tunnel."""
        return rewrite_pawflow_urls(url, f"{RUNTIME_HOST}:{self.tunnel_port}")

    def fs_url(self) -> str:
        return (f"wss://{RUNTIME_HOST}:{self.tunnel_port}"
                f"/ws/runtime-fs/{self.runtime_id}")

    def stdio_url(self, stream_id: str) -> str:
        return (f"wss://{RUNTIME_HOST}:{self.tunnel_port}"
                f"/ws/runtime-stdio/{stream_id}")

    # -- workspace --------------------------------------------------------

    def host_path(self, relay_path: str) -> str:
        """The relay host path of a path under the relay's workspace root.

        A relay serves its host directory ``host_root`` as ``root``
        (``/workspace``); a container on that host binds the same directory
        from ``host_root``. Paths outside the workspace are refused.
        """
        info = getattr(self.relay, "_relay_info", None) or {}
        root = str(info.get("root") or "").rstrip("/")
        host_root = str(info.get("host_root") or "").replace("\\", "/").rstrip("/")
        if not root or not host_root:
            raise RelayRuntimeUnavailable(
                f"execution relay '{self.relay_id}' did not report its workspace roots")
        path = posixpath.normpath(str(relay_path or ""))
        if path != root and not path.startswith(root + "/"):
            raise ValueError(
                f"{relay_path} is outside the workspace {root} of relay '{self.relay_id}'")
        return host_root + path[len(root):]

    # -- files ------------------------------------------------------------

    def copy_in(self, name: str, files: Iterable[Tuple[Path, str]],
                packages: Iterable[Tuple[Path, str]] = ()) -> None:
        """Copy server files into the container through `docker exec` only.

        ``files``: (source file, destination path); ``packages``: (source
        directory, destination directory). The archive travels in base64
        chunks as exec arguments, so no host path is involved (Windows,
        WSL and Linux relays alike).
        """
        archive = build_archive(files, packages)
        encoded = base64.b64encode(archive).decode("ascii")
        target = "/tmp/pawflow-runtime.tgz"  # nosec B108 - container tmpfs.
        self._exec(name, ["sh", "-c", f": > {target}"])
        for start in range(0, len(encoded), _COPY_CHUNK):
            chunk = encoded[start:start + _COPY_CHUNK]
            self._exec(name, ["python3", "-c",
                              "import base64,sys;open(sys.argv[1],'ab').write("
                              "base64.b64decode(sys.argv[2]))", target, chunk])
        self._exec(name, ["sh", "-c", f"tar -xzf {target} -C / && rm -f {target}"])

    def _exec(self, name: str, argv: list, timeout: float = 60):
        result = self.backend.run(["exec", "--user", "root", name, *argv],
                                  timeout=timeout, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"relay container command failed: {(result.stderr or '')[:300]}")
        return result

    # -- session view -----------------------------------------------------

    def start_session_view(self, name: str, user_slot: str) -> None:
        """Mount the session view in the container and wait until it answers."""
        self.backend.run(
            ["exec", "-d", "--user", "root", "-e", "PAWFLOW_RUNTIME_TOKEN",
             "-w", CONTAINER_RUNTIME_DIR, name, "python3", "-m",
             "pawflow_relay.runtime_fs_mount", "--url", self.fs_url(),
             "--user-slot", user_slot, "--sentinel", FS_SENTINEL],
            timeout=30, env={"PAWFLOW_RUNTIME_TOKEN": self.token}, text=True)
        deadline = time.monotonic() + _FS_READY_TIMEOUT
        while time.monotonic() < deadline:
            probe = self.backend.run(
                ["exec", "--user", "root", name, "test", "-f", FS_SENTINEL],
                timeout=10, text=True)
            if probe.returncode == 0:
                return
            time.sleep(1.0)
        raise RelayRuntimeUnavailable(
            f"the session view of the container on relay '{self.relay_id}' "
            "did not come up")

    def release(self) -> None:
        from core.cli_runtime.runtime_token import revoke_runtime
        revoke_runtime(self.runtime_id)


_PAWFLOW_HOST = re.compile(
    r"(?P<scheme>(?:https?|wss?)://)(?:[^/@\s]*@)?"
    r"(?P<host>host\.docker\.internal|localhost|127\.0\.0\.1|"
    r"\d{1,3}(?:\.\d{1,3}){3}):(?P<port>\d+)")


def rewrite_pawflow_urls(text: str, target: str, host_ip: str = "") -> str:
    """Replace PawFlow's internal address (Docker host or loopback, on the
    main listener port) by ``target`` in ``text``; userinfo is kept."""
    from core.llm_egress import _listener_port
    from core.docker_utils import get_host_ip
    port = str(_listener_port())
    internal = {"host.docker.internal", "localhost", "127.0.0.1",
                host_ip or get_host_ip()}

    def _sub(match):
        if match.group("port") != port or match.group("host") not in internal:
            return match.group(0)
        prefix = match.group(0)[:match.start("host") - match.start(0)]
        return f"{prefix}{target}"

    return _PAWFLOW_HOST.sub(_sub, text)


def build_archive(files: Iterable[Tuple[Path, str]],
                  packages: Iterable[Tuple[Path, str]] = ()) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for source, dest in files:
            source = Path(source)
            if source.is_file():
                tar.add(str(source), arcname=dest.lstrip("/"))
        for source, dest in packages:
            source = Path(source)
            if source.is_dir():
                tar.add(str(source), arcname=dest.lstrip("/"),
                        filter=_skip_caches)
    return buffer.getvalue()


def _skip_caches(info: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
    if "__pycache__" in info.name or info.name.endswith((".pyc", ".pyo")):
        return None
    return info


def resolve_relay_runtime(get, *, user_id: str, conversation_id: str,
                          agent_name: str, view: str = "sessions"
                          ) -> Optional[RelayRuntime]:
    """The service's execution relay, or None to run on the server.

    ``get(key, default)`` reads the LLM service config. A configured relay
    that is missing, disconnected or owned by another user is an error: the
    container never silently falls back to the server.
    """
    raw = get("cli_execution_relay", "")
    raw = raw.strip() if isinstance(raw, str) else ""
    if not raw:
        return None
    if "${" in raw:
        from core.expression import resolve_expression
        raw = str(resolve_expression(
            raw, owner=user_id or None,
            conversation_id=conversation_id or None) or "").strip()
        if not raw or "${" in raw:
            raise RelayRuntimeUnavailable(
                "cli_execution_relay did not resolve to a relay id for this "
                "conversation")
    from core.docker_utils import get_server_id
    from core.service_registry import ServiceRegistry
    relay = ServiceRegistry.get_instance().resolve(
        raw, user_id=user_id, conv_id=conversation_id)
    connected = getattr(relay, "is_connected", None)
    if relay is None or not callable(connected) or not connected():
        raise RelayRuntimeUnavailable(
            f"execution relay '{raw}' is not connected")
    owner = str(getattr(relay, "_user_id", "") or "")
    if owner and owner != user_id:
        raise RelayRuntimeUnavailable(
            f"execution relay '{raw}' belongs to another user")
    backend = RelayDockerBackend(
        relay, relay_id=raw, server_id=get_server_id(),
        mount_roots=_workspace_roots(relay))
    return RelayRuntime(relay_id=raw, relay=relay, backend=backend,
                        user_id=user_id, conversation_id=conversation_id,
                        agent_name=agent_name, view=view)


def _workspace_roots(relay) -> tuple:
    """The only host directory a relay container may bind: the workspace
    the relay serves (the relay host helper enforces the same root)."""
    info = getattr(relay, "_relay_info", None) or {}
    host_root = str(info.get("host_root") or "").strip()
    return (host_root,) if host_root else ()
