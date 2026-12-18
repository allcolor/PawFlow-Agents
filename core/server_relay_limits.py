"""CPU and memory limits of server-managed relay containers.

The limits are system parameters (``server_relay_cpus``,
``server_relay_memory`` and their ``server_relay_minimal_*`` counterparts).
A new container reads them when it is spawned; an admin change made from the
System Parameters dialog is also applied at once to the running containers of
that relay kind with ``docker update``, so nothing has to be restarted.
"""

import logging
import os
import re
import subprocess  # nosec B404

from core._relay_naming import _KIND_MINIMAL, _KIND_WORKSPACE, _cfg
from core.docker_utils import (
    PAWFLOW_SERVER_LABEL,
    PAWFLOW_SPAWNED_LABEL,
    docker_cmd,
    get_server_id,
)

logger = logging.getLogger(__name__)

# System parameter -> (relay kind, limit).
RELAY_LIMIT_KEYS: dict[str, tuple] = {
    "server_relay_cpus": (_KIND_WORKSPACE, "cpus"),
    "server_relay_memory": (_KIND_WORKSPACE, "memory"),
    "server_relay_minimal_cpus": (_KIND_MINIMAL, "cpus"),
    "server_relay_minimal_memory": (_KIND_MINIMAL, "memory"),
}

_CONTAINER_PREFIX = {
    _KIND_WORKSPACE: "pawflow-relay-srv-",
    _KIND_MINIMAL: "pawflow-relay-min-",
}
_MEMORY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([kmg])$")
_UNIT = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
_MIN_MEMORY = 64 * 1024 ** 2


def memory_bytes(value: str) -> int:
    """Bytes of a Docker memory size such as ``512m`` or ``6g``."""
    match = _MEMORY_RE.match(value)
    if not match:
        raise ValueError(
            f"Invalid memory size '{value}': use a number with k, m or g, "
            "for example 512m or 6g")
    return int(float(match.group(1)) * _UNIT[match.group(2)])


def normalize_limit(key: str, value) -> str:
    """Validated, canonical value for a relay limit parameter."""
    if key not in RELAY_LIMIT_KEYS:
        raise ValueError(f"Not a relay limit parameter: {key}")
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError(f"{key} cannot be empty")
    if RELAY_LIMIT_KEYS[key][1] == "memory":
        if memory_bytes(text) < _MIN_MEMORY:
            raise ValueError(f"{key} must be at least 64m")
        return text
    try:
        cpus = float(text)
    except ValueError:
        raise ValueError(f"Invalid CPU count '{text}' for {key}") from None
    host_cpus = os.cpu_count() or 1
    if not 0.01 <= cpus <= host_cpus:
        raise ValueError(f"{key} must be between 0.01 and {host_cpus} (host CPUs)")
    return text


def env_override(key: str) -> str:
    """Value forced by the server environment, which wins over the GUI."""
    return os.environ.get("PAWFLOW_" + key.upper(), "")


def effective_limit(key: str) -> str:
    """Value a relay of this kind is spawned with now."""
    return _cfg(key)


def running_relay_containers(kind: str) -> list[str]:
    """Names of the running managed relay containers of ``kind``."""
    result = subprocess.run(  # nosec B603
        docker_cmd() + [
            "ps",
            "--filter", f"label={PAWFLOW_SPAWNED_LABEL}=1",
            "--filter", f"label={PAWFLOW_SERVER_LABEL}={get_server_id()}",
            "--format", "{{.Names}}",
        ],
        check=False, capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "docker ps failed: " + (result.stderr.strip() or "no reason given"))
    prefix = _CONTAINER_PREFIX[kind]
    return sorted(name for name in result.stdout.split() if name.startswith(prefix))


def apply_running_limits(kind: str) -> dict[str, dict[str, str]]:
    """Apply the current CPU and memory limits of ``kind`` to its running
    containers. Swap mirrors ``docker run --memory`` without ``--memory-swap``:
    twice the memory. Returns ``{"updated": {name: ""}, "failed": {name: why}}``.
    """
    if kind not in _CONTAINER_PREFIX:
        raise ValueError(f"Unknown server relay kind: {kind}")
    prefix = "server_relay_minimal_" if kind == _KIND_MINIMAL else "server_relay_"
    cpus = effective_limit(prefix + "cpus")
    memory = effective_limit(prefix + "memory")
    swap = str(2 * memory_bytes(memory))
    report: dict[str, dict[str, str]] = {"updated": {}, "failed": {}}
    for name in running_relay_containers(kind):
        result = subprocess.run(  # nosec B603
            docker_cmd() + [
                "update", "--cpus", cpus, "--memory", memory,
                "--memory-swap", swap, name,
            ],
            check=False, capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            report["updated"][name] = ""
            logger.info("Relay %s limits updated: cpus=%s memory=%s", name, cpus, memory)
        else:
            reason = result.stderr.strip() or "docker update gave no reason"
            report["failed"][name] = reason
            logger.warning("Relay %s limits not updated: %s", name, reason)
    return report
