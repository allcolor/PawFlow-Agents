"""Which backend runs a given container: by container name.

Pools create their container names (``pf-<server>-<kind>-<hex>``) and
address every later Docker command by that name. A container started on a
relay host is bound here at spawn; every command naming it is then sent to
that relay. Unbound names run on the server exactly as before
(``subprocess.run(docker_cmd() + args)`` in the caller's module, so the
existing call sites and their tests are unchanged).
"""

from __future__ import annotations

import subprocess  # nosec B404 - Docker process control.
import threading
from typing import Callable, Dict, Sequence

_lock = threading.Lock()
_by_name: Dict[str, object] = {}

# `docker exec` options that take a value.
_EXEC_VALUE_FLAGS = frozenset({"-u", "--user", "-e", "--env", "-w",
                               "--workdir", "--env-file", "--detach-keys"})


def bind(name: str, backend) -> None:
    """Route every later Docker command naming ``name`` to ``backend``."""
    if not name:
        raise ValueError("container name is required")
    with _lock:
        _by_name[name] = backend


def unbind(name: str) -> None:
    with _lock:
        _by_name.pop(name, None)


def backend_for(name: str):
    """The relay backend of ``name``, or None for a server container."""
    with _lock:
        return _by_name.get(name)


def container_name_of(args: Sequence[str]) -> str:
    """The container a Docker argv addresses ('' when none)."""
    args = list(args)
    if not args:
        return ""
    verb, rest = args[0], args[1:]
    if verb == "run":
        for i, arg in enumerate(rest):
            if arg == "--name" and i + 1 < len(rest):
                return rest[i + 1]
            if arg.startswith("--name="):
                return arg.split("=", 1)[1]
        return ""
    if verb == "exec":
        i = 0
        while i < len(rest):
            arg = rest[i]
            if not arg.startswith("-"):
                return arg
            i += 2 if arg in _EXEC_VALUE_FLAGS else 1
        return ""
    if verb == "cp":
        for arg in rest:
            if ":" in arg and not arg.startswith("/") and not (
                    len(arg) > 2 and arg[1] == ":" and arg[2] in "\\/"):
                return arg.split(":", 1)[0]
        return ""
    if verb in ("inspect", "rm", "kill", "logs"):
        names = [a for a in rest if not a.startswith("-")]
        # `inspect -f FORMAT NAME`: the format is a flag value.
        if verb == "inspect" and "-f" in rest:
            fmt_index = rest.index("-f") + 1
            names = [a for j, a in enumerate(rest)
                     if not a.startswith("-") and j != fmt_index]
        return names[-1] if names else ""
    return ""


def docker_run(args: Sequence[str], local: Callable[..., subprocess.CompletedProcess],
               **kwargs) -> subprocess.CompletedProcess:
    """Run ``docker <args>`` where the named container lives.

    ``local`` is the caller's ``lambda a, **kw: subprocess.run(docker_cmd()
    + a, **kw)``; it runs everything that is not bound to a relay.
    """
    args = list(args)
    backend = backend_for(container_name_of(args))
    if backend is None:
        return local(args, **kwargs)
    return backend.run(
        args, timeout=kwargs.get("timeout") or 30,
        input=kwargs.get("input"), env=kwargs.get("env"),
        text=bool(kwargs.get("text", False)))


def _reset_for_tests() -> None:
    with _lock:
        _by_name.clear()
