"""Run Docker commands on the server or on a relay execution host.

Pools call ``backend.run(args)`` instead of
``subprocess.run(docker_cmd() + args)``. The local backend is exactly that;
the relay backend validates the argv (``pawflow_relay.cli_runtime_policy``)
and sends it to the relay host helper's ``cli_runtime`` action, which
validates it again and runs ``docker <args>`` without a shell
(``pawflow_relay._host_cli_runtime``). A container started through one backend
is always controlled through the same one: pools keep the backend on the
container state.
"""

from __future__ import annotations

import logging
import re
import subprocess  # nosec B404 - Docker process control is this module's job.
from typing import Mapping, Optional, Protocol, Sequence

from pawflow_relay.cli_runtime_policy import (  # noqa: F401 - re-exported
    env_names,
    pick_env,
    split_env_values,
    validate_docker_args,
)

logger = logging.getLogger(__name__)

# How `docker run` reports an image that is neither local nor pullable.
_MISSING_IMAGE = re.compile(
    r"Unable to find image|pull access denied|repository does not exist"
    r"|No such image", re.IGNORECASE)


class RelayRuntimeUnavailable(RuntimeError):
    """The execution relay is missing or disconnected; never fall back."""


class DockerBackend(Protocol):
    location: str

    def run(self, args: Sequence[str], *, timeout: float = 30,
            input: Optional[str] = None,
            env: Optional[Mapping[str, str]] = None,
            text: bool = True) -> subprocess.CompletedProcess: ...

    def write_file(self, path: str, data: bytes) -> None: ...


class LocalDockerBackend:
    """The server's own Docker daemon (current behavior)."""

    location = "server"

    def run(self, args, *, timeout=30, input=None, env=None, text=True):
        from core.docker_utils import docker_cmd
        merged = None
        if env:
            import os
            merged = dict(os.environ)
            merged.update(env)
        return subprocess.run(  # nosec B603
            docker_cmd() + list(args), capture_output=True, text=text,
            timeout=timeout, input=input, env=merged)

    def write_file(self, path: str, data: bytes) -> None:
        with open(path, "wb") as handle:
            handle.write(data)

    def __repr__(self) -> str:
        return "LocalDockerBackend()"


_LOCAL = LocalDockerBackend()


def local_backend() -> LocalDockerBackend:
    return _LOCAL


class RelayDockerBackend:
    """Docker on a relay's host, through its host helper.

    ``mount_roots`` are the host paths containers may bind (the session view
    and the relay's workspace roots); ``image_prefixes`` the images the relay
    accepts.
    """

    def __init__(self, relay, *, relay_id: str, server_id: str,
                 mount_roots: Sequence[str],
                 image_prefixes: Sequence[str] = ("pawflow-claude-code:",)):
        self._relay = relay
        self.relay_id = relay_id
        self.location = f"relay:{relay_id}"
        self._server_id = server_id
        self._mount_roots = tuple(mount_roots)
        self._image_prefixes = tuple(image_prefixes)

    def _require_connected(self) -> None:
        connected = getattr(self._relay, "is_connected", None)
        if connected is None or not connected():
            raise RelayRuntimeUnavailable(
                f"execution relay '{self.relay_id}' is not connected")

    def run(self, args, *, timeout=30, input=None, env=None, text=True):
        # Values of `-e NAME=value` travel in the request environment,
        # never in an argv the relay runs or logs.
        args, inline_env = split_env_values(args)
        env = {**dict(env or {}), **inline_env}
        argv = validate_docker_args(
            args, server_id=self._server_id,
            image_prefixes=self._image_prefixes,
            mount_roots=self._mount_roots)
        if input is not None:
            raise ValueError("stdin is not supported on a relay execution host")
        self._require_connected()
        result = self._relay.cli_runtime(
            argv, server_id=self._server_id, timeout=timeout,
            env=dict(env or {}))
        if not isinstance(result, dict):
            raise RelayRuntimeUnavailable(
                f"execution relay '{self.relay_id}' returned no result")
        if result.get("ok") is False and "returncode" not in result:
            raise RelayRuntimeUnavailable(
                f"execution relay '{self.relay_id}': "
                f"{result.get('error') or 'docker command failed'}")
        stdout = str(result.get("stdout") or "")
        stderr = str(result.get("stderr") or "")
        code = int(result.get("returncode", 1))
        if code != 0 and argv[0] == "run" and _MISSING_IMAGE.search(stderr):
            stderr += (
                f"\nThe CLI image is not on relay '{self.relay_id}': build it "
                "there with PawFlow Relay Desktop (Build CLI Image) or "
                "docker/claude-code/build.sh.")
        if not text:
            return subprocess.CompletedProcess(
                ["docker", *argv], code, stdout.encode(), stderr.encode())
        return subprocess.CompletedProcess(["docker", *argv], code, stdout, stderr)

    def write_file(self, path: str, data: bytes) -> None:
        """Write a file on the relay host (staging for `docker cp`)."""
        self._require_connected()
        from pawflow_relay.cli_runtime_policy import normalize_host_path
        target = normalize_host_path(path)
        if not any(target.startswith(normalize_host_path(root) + "/")
                   for root in self._mount_roots):
            raise PermissionError(f"staging path outside the relay roots: {path}")
        self._relay.write_file(path, bytes(data), local=True)

    def __repr__(self) -> str:
        return f"RelayDockerBackend({self.relay_id!r})"
