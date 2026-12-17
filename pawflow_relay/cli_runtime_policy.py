"""Which Docker commands PawFlow may run on a relay host.

A relay execution host runs CLI containers for PawFlow, nothing else. Every
argv sent there is checked here first: an allowlisted verb, PawFlow labels on
every container it creates, an approved image, bind mounts only from the
roots the relay declared, and none of the flags that would hand the
container the host (privileged mode, host namespaces, the Docker socket).

The server enforces this before sending (core.cli_runtime.docker_backend)
and the relay host helper enforces it again before running anything
(pawflow_relay._host_cli_runtime, docs/RELAY_CLI_EXECUTION_PLAN.md,
section 6). This module is the single copy both sides import.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Mapping, Sequence


class RuntimePolicyError(PermissionError):
    """An argv that a relay execution host must not run."""


_VERBS = frozenset({"run", "exec", "cp", "inspect", "rm", "ps", "image",
                    "logs", "kill"})
# Verbs that address an existing container: the relay checks its labels.
TARGET_VERBS = frozenset({"exec", "cp", "inspect", "rm", "logs", "kill"})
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
# `docker exec` options that take a value.
_EXEC_VALUE_FLAGS = frozenset({"-u", "--user", "-e", "--env", "-w",
                               "--workdir", "--env-file", "--detach-keys"})


def target_names(args: Sequence[str]) -> List[str]:
    """Every existing container a Docker argv addresses (none for `run`)."""
    args = list(args)
    if not args:
        return []
    verb, rest = args[0], args[1:]
    if verb == "exec":
        i = 0
        while i < len(rest):
            arg = rest[i]
            if not arg.startswith("-"):
                return [arg]
            i += 2 if arg in _EXEC_VALUE_FLAGS else 1
        return []
    if verb == "cp":
        return [arg.split(":", 1)[0] for arg in rest
                if ":" in arg and not arg.startswith("/") and not (
                    len(arg) > 2 and arg[1] == ":" and arg[2] in "\\/")]
    if verb in ("inspect", "rm", "kill", "logs"):
        # `inspect -f FORMAT NAME`: the format is a flag value.
        skip = rest.index("-f") + 1 if verb == "inspect" and "-f" in rest else -1
        return [a for j, a in enumerate(rest)
                if not a.startswith("-") and j != skip]
    return []


def container_name_of(args: Sequence[str]) -> str:
    """The container a Docker argv addresses ('' when none)."""
    args = list(args)
    if args and args[0] == "run":
        rest = args[1:]
        for i, arg in enumerate(rest):
            if arg == "--name" and i + 1 < len(rest):
                return rest[i + 1]
            if arg.startswith("--name="):
                return arg.split("=", 1)[1]
        return ""
    names = target_names(args)
    return names[-1] if names else ""


def split_exec_args(args: Sequence[str]):
    """``(options, container, command)`` of a `docker exec` argv given
    without the `exec` verb; ``container`` is '' when there is none."""
    args = [str(a) for a in args]
    i = 0
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-"):
            return args[:i], arg, args[i + 1:]
        i += 2 if arg in _EXEC_VALUE_FLAGS else 1
    return args, "", []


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
    if verb == "ps" and not _filters_on_spawned_label(args[1:]):
        raise RuntimePolicyError(
            "docker ps must filter on the PawFlow spawned label")
    return args


def _filters_on_spawned_label(args: Sequence[str]) -> bool:
    wanted = f"label={_SPAWNED_LABEL}"
    for i, arg in enumerate(args):
        if arg == "--filter" and i + 1 < len(args) and args[i + 1] == wanted:
            return True
        if arg == f"--filter={wanted}":
            return True
    return False


def target_labels_ok(labels: object, server_id: str) -> bool:
    """Whether a container's labels mark it as spawned by ``server_id``."""
    if not isinstance(labels, dict) or not server_id:
        return False
    return (labels.get("org.pawflow.spawned") == "1"
            and labels.get("org.pawflow.server-id") == server_id)


def env_names(args: Sequence[str]) -> List[str]:
    """Names passed as bare `-e NAME` (value taken from the environment)."""
    names: List[str] = []
    for i, arg in enumerate(args):
        if arg in ("-e", "--env") and i + 1 < len(args) and "=" not in args[i + 1]:
            names.append(args[i + 1])
    return names


def pick_env(env: Mapping[str, str], names: Sequence[str]) -> Dict[str, str]:
    return {name: str(env[name]) for name in names if name in env}


def split_env_values(args: Sequence[str]):
    """Move `-e NAME=value` of a `run`/`exec` into an environment.

    Returns ``(argv, env)`` where every option `-e NAME=value` placed before
    the image/container became `-e NAME` and ``env[NAME] = value``: values
    never appear in a command line the relay runs or logs. Arguments after
    the image/container belong to the command and are left untouched.
    """
    args = [str(a) for a in args]
    if not args or args[0] not in ("run", "exec"):
        return args, {}
    value_flags = _RUN_VALUE_FLAGS if args[0] == "run" else _EXEC_VALUE_FLAGS
    out, env = [args[0]], {}
    i = 1
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-"):
            out.extend(args[i:])
            break
        name, inline = _split_flag(arg)
        if name in ("-e", "--env"):
            value = inline if inline is not None else (
                args[i + 1] if i + 1 < len(args) else "")
            i += 1 if inline is not None else 2
            if "=" in value:
                key, val = value.split("=", 1)
                env[key] = val
                value = key
            out.extend(["-e", value])
            continue
        out.append(arg)
        if name in value_flags and inline is None and i + 1 < len(args):
            out.append(args[i + 1])
            i += 2
        else:
            i += 1
    return out, env
