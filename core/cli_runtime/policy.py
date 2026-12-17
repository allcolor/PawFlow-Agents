"""Which Docker commands PawFlow may run on a relay host.

A relay execution host runs CLI containers for PawFlow, nothing else. Every
argv sent there is checked here first: an allowlisted verb, PawFlow labels on
every container it creates, an approved image, bind mounts only from the
roots the relay declared, and none of the flags that would hand the
container the host (privileged mode, host namespaces, the Docker socket).

The server enforces this before sending; the relay host helper will enforce
the same rules on its side (docs/RELAY_CLI_EXECUTION_PLAN.md, section 6).
"""

from __future__ import annotations

import re
from typing import Iterable, List, Sequence


class RuntimePolicyError(PermissionError):
    """An argv that a relay execution host must not run."""


_VERBS = frozenset({"run", "exec", "cp", "inspect", "rm", "ps", "image",
                    "logs", "kill"})
_IMAGE_SUBVERBS = frozenset({"inspect"})
_SPAWNED_LABEL = "org.pawflow.spawned=1"
_SERVER_LABEL = "org.pawflow.server-id="
_FORBIDDEN_RUN_FLAGS = frozenset({
    "--privileged", "--pid", "--ipc", "--uts", "--userns", "--cgroupns",
    "--volumes-from", "--mount", "--cap-drop",
    "--device-cgroup-rule", "--gpus",
})
_ALLOWED_CAPS = frozenset({"SYS_ADMIN"})
_ALLOWED_DEVICES = frozenset({"/dev/fuse"})
# Flags of `docker run` that take a value as the next argv element.
_RUN_VALUE_FLAGS = frozenset({
    "--name", "--label", "-v", "--volume", "--add-host", "--cap-add",
    "--device", "--shm-size", "--tmpfs", "--user", "-u", "--entrypoint",
    "--cpus", "--memory", "-m", "-e", "--env", "-w", "--workdir",
    "--network", "--memory-swap", "--pids-limit", "--restart", "--hostname",
    "--ulimit", "--stop-timeout", "--security-opt",
})
# The in-container FUSE session view needs mount(2); docker-default
# AppArmor denies it on Linux hosts. Nothing else is accepted.
_ALLOWED_SECURITY_OPTS = frozenset({"apparmor=unconfined"})
_RUN_BOOL_FLAGS = frozenset({"-d", "--detach", "--rm", "--init", "-i", "-t",
                             "-it", "--interactive", "--tty"})


def _split_flag(arg: str):
    if arg.startswith("--") and "=" in arg:
        name, value = arg.split("=", 1)
        return name, value
    return arg, None


_WINDOWS_ABS = re.compile(r"^[A-Za-z]:[\\/]")


def is_host_abs(path: str) -> bool:
    """Absolute on a POSIX host or a Windows host (C:\\... or C:/...)."""
    return path.startswith("/") or bool(_WINDOWS_ABS.match(path))


def normalize_host_path(path: str) -> str:
    """Comparable form: forward slashes; Windows paths case-folded."""
    value = path.replace("\\", "/")
    if _WINDOWS_ABS.match(path):
        value = value.lower()
    return value.rstrip("/") or "/"


def _mount_source(spec: str) -> str:
    if _WINDOWS_ABS.match(spec):
        return spec[:2] + spec[2:].split(":", 1)[0]
    return spec.split(":", 1)[0]


def _check_mount(spec: str, roots: Sequence[str]) -> None:
    source = _mount_source(spec)
    if not is_host_abs(source):
        raise RuntimePolicyError(f"named volumes are not allowed: {source}")
    normalized = normalize_host_path(source)
    if "/../" in normalized + "/":
        raise RuntimePolicyError(f"mount source escapes its root: {source}")
    if "docker.sock" in normalized or "docker_engine" in normalized:
        raise RuntimePolicyError("the Docker socket cannot be mounted")
    for root in roots:
        root = normalize_host_path(root) if root else ""
        if root and (normalized == root or normalized.startswith(root + "/")):
            return
    raise RuntimePolicyError(f"mount source outside the allowed roots: {source}")


def _validate_run(args: List[str], *, server_id: str, image_prefixes:
                  Sequence[str], mount_roots: Sequence[str]) -> None:
    labels: List[str] = []
    image = ""
    i = 0
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-"):
            image = arg
            break
        name, inline = _split_flag(arg)
        if name in _FORBIDDEN_RUN_FLAGS:
            raise RuntimePolicyError(f"docker run flag not allowed: {name}")
        if name in _RUN_BOOL_FLAGS:
            i += 1
            continue
        if name not in _RUN_VALUE_FLAGS:
            raise RuntimePolicyError(f"docker run flag not allowed: {name}")
        if inline is None:
            if i + 1 >= len(args):
                raise RuntimePolicyError(f"docker run flag without value: {name}")
            value = args[i + 1]
            i += 2
        else:
            value = inline
            i += 1
        if name == "--label":
            labels.append(value)
        elif name in ("-v", "--volume"):
            _check_mount(value, mount_roots)
        elif name == "--cap-add" and value.upper() not in _ALLOWED_CAPS:
            raise RuntimePolicyError(f"capability not allowed: {value}")
        elif name == "--device" and value.split(":", 1)[0] not in _ALLOWED_DEVICES:
            raise RuntimePolicyError(f"device not allowed: {value}")
        elif name == "--network" and (
                value == "host" or value.startswith("container:")):
            raise RuntimePolicyError(f"network not allowed: {value}")
        elif name == "--security-opt" and value not in _ALLOWED_SECURITY_OPTS:
            raise RuntimePolicyError(f"security option not allowed: {value}")
        elif name in ("-e", "--env") and "=" in value:
            # Values travel in the request environment, never in argv.
            key = value.split("=", 1)[0]
            if key.upper().endswith(("TOKEN", "KEY", "SECRET", "PASSWORD")):
                raise RuntimePolicyError(
                    f"secret {key} must be passed by name, not in argv")
    if not image:
        raise RuntimePolicyError("docker run without an image")
    if not any(image.startswith(prefix) for prefix in image_prefixes):
        raise RuntimePolicyError(f"image not allowed on this relay: {image}")
    if _SPAWNED_LABEL not in labels:
        raise RuntimePolicyError("docker run without the PawFlow spawned label")
    if f"{_SERVER_LABEL}{server_id}" not in labels:
        raise RuntimePolicyError("docker run without this server's label")


def validate_docker_args(args: Iterable[str], *, server_id: str,
                         image_prefixes: Sequence[str] = ("pawflow-claude-code:",),
                         mount_roots: Sequence[str] = ()) -> List[str]:
    """Return ``args`` as a list when a relay host may run them.

    ``exec``/``cp``/``inspect``/``rm``/``logs``/``kill`` target a container;
    the caller checks that the container carries this server's label (it
    only ever addresses containers it created, by name).
    """
    args = [str(a) for a in args]
    if not args:
        raise RuntimePolicyError("empty docker command")
    verb = args[0]
    if verb not in _VERBS:
        raise RuntimePolicyError(f"docker verb not allowed: {verb}")
    if verb == "image" and (len(args) < 2 or args[1] not in _IMAGE_SUBVERBS):
        raise RuntimePolicyError("only `docker image inspect` is allowed")
    if verb == "run":
        _validate_run(args[1:], server_id=server_id,
                      image_prefixes=image_prefixes, mount_roots=mount_roots)
    if verb == "exec":
        for arg in args[1:]:
            if not arg.startswith("-"):
                break
            if arg in ("--privileged",):
                raise RuntimePolicyError("docker exec --privileged is not allowed")
    if verb == "cp":
        for arg in args[1:]:
            if arg.startswith("-") or is_host_abs(arg):
                continue
            # container:path
            if ":" in arg and arg.split(":", 1)[1].startswith("/"):
                continue
            raise RuntimePolicyError("docker cp paths must be absolute")
    return args
