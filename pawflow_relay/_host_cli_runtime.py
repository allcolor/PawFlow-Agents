"""``cli_runtime`` host action: Docker commands of relay-hosted CLI containers.

PawFlow starts and drives its CLI containers on this host through this
action only (docs/RELAY_CLI_EXECUTION_PLAN.md, section 6). The relay checks
every argv itself, whatever the server already checked:

- the shared policy (pawflow_relay.cli_runtime_policy): allowlisted verbs,
  PawFlow labels and image on `run`, bind mounts only from this relay's own
  workspace root, no flag that hands the container the host, `ps` filtered
  on PawFlow containers;
- a command that addresses an existing container runs only when that
  container carries the PawFlow labels of the requesting server;
- `docker` runs without a shell, with only the variables its argv names.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # nosec B404 - running docker is this action's job.

from pawflow_relay.cli_runtime_policy import (
    TARGET_VERBS,
    RuntimePolicyError,
    env_names,
    pick_env,
    target_labels_ok,
    target_names,
    validate_docker_args,
)

logger = logging.getLogger(__name__)

IMAGE_PREFIXES = ("pawflow-claude-code:",)
_DEFAULT_TIMEOUT = 30.0
_MAX_TIMEOUT = 600.0


def run_cli_runtime(req: dict, *, run=None, mount_roots=()) -> dict:
    """Validate and run ``docker <argv>``; {stdout, stderr, returncode}.

    ``mount_roots`` are the host directories a container may bind: the
    relay's workspace root, never a path the request names.
    """
    run = run or subprocess.run
    argv = req.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise RuntimePolicyError("argv must be a list of strings")
    server_id = str(req.get("server_id") or "")
    if not server_id:
        raise RuntimePolicyError("server_id is required")
    args = validate_docker_args(argv, server_id=server_id,
                                image_prefixes=IMAGE_PREFIXES,
                                mount_roots=tuple(mount_roots))
    timeout = _timeout(req.get("timeout"))
    if args[0] in TARGET_VERBS:
        names = target_names(args)
        if not names:
            raise RuntimePolicyError("docker command without a target container")
        for name in names:
            if not _owned(name, server_id, run):
                return {"stdout": "", "returncode": 1,
                        "stderr": f"Error: no PawFlow container named {name}\n"}
    supplied = req.get("env") if isinstance(req.get("env"), dict) else {}
    env = dict(os.environ)
    env.update(pick_env(supplied, env_names(args)))
    logger.info("[cli_runtime] docker %s", " ".join(args))
    try:
        proc = run(["docker", *args], capture_output=True, text=True,  # nosec B603 B607
                   timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        return {"stdout": "", "returncode": 124,
                "stderr": f"docker {args[0]} timed out after {timeout:g}s\n"}
    return {"stdout": proc.stdout or "", "stderr": proc.stderr or "",
            "returncode": proc.returncode}


def _timeout(value) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return min(max(seconds, 1.0), _MAX_TIMEOUT)


def _owned(name: str, server_id: str, run) -> bool:
    """Whether ``name`` is a container this server spawned on this host."""
    try:
        proc = run(["docker", "inspect", "-f", "{{json .Config.Labels}}",  # nosec B603 B607
                    "--type", "container", name],
                   capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    try:
        labels = json.loads((proc.stdout or "").strip() or "null")
    except ValueError:
        return False
    return target_labels_ok(labels, server_id)
