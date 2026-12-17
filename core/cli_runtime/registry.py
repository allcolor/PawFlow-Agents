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
from typing import Callable, Dict, Optional, Sequence

from pawflow_relay.cli_runtime_policy import container_name_of

_lock = threading.Lock()
_by_name: Dict[str, tuple] = {}


def bind(name: str, backend, on_release: Optional[Callable[[], None]] = None) -> None:
    """Route every later Docker command naming ``name`` to ``backend``.

    ``on_release`` runs once when the container is removed (its runtime
    token is revoked there).
    """
    if not name:
        raise ValueError("container name is required")
    with _lock:
        _by_name[name] = (backend, on_release)


def unbind(name: str) -> None:
    with _lock:
        entry = _by_name.pop(name, None)
    if entry is not None and entry[1] is not None:
        try:
            entry[1]()
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "runtime release of %s failed", name, exc_info=True)


def backend_for(name: str):
    """The relay backend of ``name``, or None for a server container."""
    with _lock:
        entry = _by_name.get(name)
    return entry[0] if entry is not None else None


def docker_run(args: Sequence[str], local: Callable[..., subprocess.CompletedProcess],
               **kwargs) -> subprocess.CompletedProcess:
    """Run ``docker <args>`` where the named container lives.

    ``local`` is the caller's ``lambda a, **kw: subprocess.run(docker_cmd()
    + a, **kw)``; it runs everything that is not bound to a relay.
    """
    args = list(args)
    name = container_name_of(args)
    backend = backend_for(name)
    if backend is None:
        return local(args, **kwargs)
    # Only the variables the argv names (`-e NAME`) travel to the relay,
    # never the caller's whole environment.
    from core.cli_runtime.docker_backend import env_names, pick_env
    env = pick_env(kwargs.get("env") or {}, env_names(args)) or None
    result = backend.run(
        args, timeout=kwargs.get("timeout") or 30,
        input=kwargs.get("input"), env=env,
        text=bool(kwargs.get("text", False)))
    if args[0] == "rm" and result.returncode == 0:
        unbind(name)
    return result


def docker_popen(args: Sequence[str], local: Callable[..., object], **kwargs):
    """``Popen(docker <args>)`` where the named container lives.

    ``local`` is the caller's ``lambda a, **kw: subprocess.Popen(docker_cmd()
    + a, **kw)``. A `docker exec` on a relay-bound container becomes a
    dial-back stream (core.cli_runtime.relay_stdio) with the same Popen API.
    """
    args = list(args)
    backend = backend_for(container_name_of(args))
    if backend is None:
        return local(args, **kwargs)
    if not args or args[0] != "exec":
        raise ValueError("only `docker exec` streams run on a relay host")
    from core.cli_runtime.relay_stdio import launch
    return launch(backend, args[1:], **kwargs)


def _reset_for_tests() -> None:
    with _lock:
        _by_name.clear()
