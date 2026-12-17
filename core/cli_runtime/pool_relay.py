"""Stream-provider pool containers on a relay host.

The ``claude -p``, ``codex app-server`` and ``gemini`` pools run one CLI
process per container through ``docker exec -i``. For a service with
``cli_execution_relay`` (docs/RELAY_CLI_EXECUTION_PLAN.md) their container
starts on the relay host instead: no server bind mount, the session view
mounted by the container itself, runtime files copied by ``docker exec``,
and the long-lived process reached through a dial-back stream
(core.cli_runtime.relay_stdio). This module holds what the three pools
share.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
# The files the server-side pools bind into /opt/pawflow.
RUNTIME_FILES = (
    (_PROJECT_ROOT / "tools" / "mcp_bridge.py", "/opt/pawflow/mcp_bridge.py"),
    (_PROJECT_ROOT / "core" / "tool_json.py", "/opt/pawflow/tool_json.py"),
    (_PROJECT_ROOT / "docker" / "pawflow_sdk" / "pawflow.py", "/opt/pawflow/pawflow.py"),
)
RUNTIME_PACKAGES = (
    (_PROJECT_ROOT / "pawflow_relay", "/opt/pawflow/pawflow_relay"),
)


def relay_runtime_for(client, *, user_id: str, conversation_id: str,
                      agent_name: str):
    """RelayRuntime of a relay-executed service, else None (server)."""
    getter = getattr(client, "_cfg", None)
    if not callable(getter):
        return None
    from core.cli_runtime.relay_runtime import resolve_relay_runtime
    return resolve_relay_runtime(
        getter, user_id=user_id, conversation_id=conversation_id,
        agent_name=agent_name)


def spawn_pool_container(relay_runtime, *, name: str, kind: str, image: str,
                         run_flags: Iterable[str], user_slot: str = "",
                         extra_files: Iterable = ()) -> str:
    """Start ``name`` on the relay host, ready for ``docker exec``.

    ``run_flags`` are the pool's own `docker run` options (limits, user,
    tmpfs, capabilities); a bind mount is accepted only from the relay's
    own workspace root (policy on both sides).
    The container mounts the runtime's session view at ``user_slot``
    (default ``/cc_sessions_host/<user>``), ``/filestore`` and ``/skills``;
    ``extra_files`` are (source, destination) runtime files beyond the
    MCP bridge set.
    """
    from core.cli_runtime import registry
    from core.docker_utils import pawflow_container_labels
    run_flags = list(run_flags)
    relay_runtime.prepare()
    backend = relay_runtime.backend
    registry.bind(name, backend, on_release=relay_runtime.release)
    result = backend.run(
        ["run", "-d", "--rm", "--name", name, "--init",
         *pawflow_container_labels(kind), *run_flags,
         *relay_runtime.run_args(),
         "--entrypoint", "/usr/bin/sleep", image, "infinity"],
        timeout=60, text=True)
    if result.returncode != 0:
        registry.unbind(name)
        raise RuntimeError(
            f"Failed to spawn pool container {name} on relay "
            f"'{relay_runtime.relay_id}': {(result.stderr or '').strip()[:300]}")
    try:
        relay_runtime.copy_in(name, [*RUNTIME_FILES, *extra_files],
                              packages=RUNTIME_PACKAGES)
        backend.run(["exec", "--user", "root", name, "chronyd"],
                    timeout=5, text=True)
        relay_runtime.start_session_view(
            name, user_slot or f"/cc_sessions_host/{relay_runtime.user_id}")
    except Exception:
        removed = backend.run(["rm", "-f", name], timeout=15, text=True)
        if removed.returncode == 0:
            registry.unbind(name)
        raise
    logger.info("[pool-relay] %s started on relay %s", name,
                relay_runtime.relay_id)
    return name


def runtime_of(container: str):
    """The RelayRuntime of a relay-hosted container, else None."""
    from core.cli_runtime.registry import backend_for
    return getattr(backend_for(container), "runtime", None)


def for_container(container: str, env: Optional[Dict[str, str]],
                  args: List[str]) -> Tuple[Optional[Dict[str, str]], List[str]]:
    """Point the PawFlow URLs of a launch at the tunnel when relay-hosted."""
    runtime = runtime_of(container)
    if runtime is None:
        return env, args
    env = ({key: runtime.runtime_url(str(value)) for key, value in env.items()}
           if env else env)
    return env, [runtime.runtime_url(str(arg)) for arg in args]


def for_mcp_servers(container: str, servers):
    """MCP server specs sent to a relay-hosted CLI, URLs on the tunnel."""
    runtime = runtime_of(container) if container else None
    if runtime is None or not servers:
        return servers
    import json
    return json.loads(runtime.runtime_url(json.dumps(servers)))


def acquire_relay_container(pool, relay_runtime, *, prefix: str, kind: str,
                            label: str, info_factory) -> str:
    """Shared ``acquire`` of the stream pools for a relay execution host.

    ``info_factory(name)`` builds the pool's active-container record.
    """
    import uuid
    with pool._lock:
        pool._ensure_reaper()
        if len(pool._active) + len(pool._ready) >= pool.max_containers:
            raise RuntimeError(
                f"{label} pool exhausted: active={len(pool._active)} "
                f"+ ready={len(pool._ready)} == max={pool.max_containers}")
    name = spawn_pool_container(
        relay_runtime, name=f"{prefix}{uuid.uuid4().hex[:8]}", kind=kind,
        image=pool.image, run_flags=[
            "--cpus", pool.cpu_limit, "--memory", pool.memory_limit,
            "--add-host", "host.docker.internal:host-gateway",
            "--user", f"{pool.run_uid}:{pool.run_gid}",
            "-e", "HOME=/home/pawflow", "-e", "USER=pawflow",
            "--shm-size", "512m",
            "--tmpfs", "/tmp:rw,nosuid,size=512m",  # nosec B108 - container tmpfs.
            "--cap-add", "SYS_ADMIN",
        ])
    with pool._lock:
        pool._active[name] = info_factory(name)
    logger.info("Pool acquire [relay %s]: %s", relay_runtime.relay_id, name)
    return name


def rewrite_files(runtime, paths: Iterable) -> None:
    """Point the PawFlow URLs of config files at the tunnel, in place."""
    if not getattr(runtime, "tunnel_port", 0):
        raise RuntimeError("relay runtime is not prepared (no tunnel port)")
    for path in paths:
        path = Path(path)
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        rewritten = runtime.runtime_url(text)
        if rewritten != text:
            path.write_text(rewritten, encoding="utf-8")
