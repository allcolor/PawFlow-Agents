"""Long-lived CLI processes in relay-hosted containers (dial-back).

Stream providers (``claude -p``, ``codex app-server``, ``gemini``) keep a
``docker exec -i`` open for a whole turn and talk to it over stdin/stdout.
On a relay host that pipe cannot be a local subprocess. Instead
(docs/RELAY_CLI_EXECUTION_PLAN.md, section 7, option B):

1. the server registers a stream (id + single-use secret) and returns a
   :class:`RelayStdioProcess`, a ``subprocess.Popen`` look-alike whose
   ``stdin``/``stdout``/``stderr`` are real OS pipes;
2. it starts ``docker exec -d ... python3 stdio_dialback.py --url
   wss://pawflow-runtime:<port>/ws/runtime-stdio/<id> -- <command>`` on the
   relay (``cli_runtime``), the secret passed by name in the environment;
3. the dial-back agent runs the command and connects back through the
   relay's reverse runtime tunnel (``services.runtime_stdio_endpoint``);
   binary frames carry the streams (first byte: 0 stdin, 1 stdout,
   2 stderr), text frames carry control messages (started, exit, signal,
   stdin_eof).

``kill()``/``terminate()`` behave like killing the local ``docker exec``
client: the process is reported dead at once (pipes closed) and the signal
is forwarded to the command's process group in the container.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import select
import signal
import subprocess  # nosec B404 - Popen-compatible constants only.
import threading
import uuid
from typing import Dict, Optional, Tuple

from pawflow_relay.cli_runtime_policy import env_names, pick_env, split_exec_args

logger = logging.getLogger(__name__)

DIALBACK = "/opt/pawflow/pawflow_relay/stdio_dialback.py"
STDIN, STDOUT, STDERR = 0, 1, 2
CONNECT_TIMEOUT = 30.0
_LOST_CODE = 255
_TTY_FLAGS = frozenset({"-i", "-t", "-it", "-ti", "--interactive", "--tty"})

_pending: Dict[str, Tuple[str, "RelayStdioProcess"]] = {}
_pending_lock = threading.Lock()


def _register(stream_id: str, secret: str, proc: "RelayStdioProcess") -> None:
    with _pending_lock:
        _pending[stream_id] = (secret, proc)


def _unregister(stream_id: str) -> None:
    with _pending_lock:
        _pending.pop(stream_id, None)


def claim(stream_id: str, secret: str) -> Optional["RelayStdioProcess"]:
    """The process waiting for ``stream_id`` if ``secret`` matches (once)."""
    with _pending_lock:
        entry = _pending.get(stream_id)
        if entry is None or not hmac.compare_digest(entry[0], str(secret or "")):
            return None
        del _pending[stream_id]
        return entry[1]


def _open(fd: int, mode: str, *, text: bool, bufsize: int, encoding, errors):
    if not text:
        return os.fdopen(fd, mode + "b", buffering=-1 if bufsize == 1 else bufsize)
    return os.fdopen(fd, mode, buffering=bufsize, encoding=encoding,
                     errors=errors)


def _file_fd(value) -> Optional[int]:
    """A private copy of the fd of a file target (int or file object)."""
    if isinstance(value, int) and value >= 0:
        return os.dup(value)
    fileno = getattr(value, "fileno", None)
    if callable(fileno):
        return os.dup(fileno())
    return None


_STREAM_CONSTANTS = (None, subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT)


class RelayStdioProcess:
    """``subprocess.Popen`` look-alike for a dial-back stream."""

    def __init__(self, args, *, stdin=None, stdout=None, stderr=None,
                 text=False, universal_newlines=None, encoding=None,
                 errors=None, bufsize=-1, **_ignored):
        if stdin not in (None, subprocess.PIPE, subprocess.DEVNULL):
            raise ValueError("stdin must be PIPE, DEVNULL or None on a relay")
        if stdout == subprocess.STDOUT:
            raise ValueError("stdout cannot be STDOUT")
        self.args = list(args)
        self.pid = 0
        self.returncode: Optional[int] = None
        text = bool(text or universal_newlines or encoding or errors)
        opts = dict(text=text, bufsize=bufsize, encoding=encoding, errors=errors)
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._connected = threading.Event()
        self._loop = None
        self._writer = None
        self._send_lock = None
        self._in_r = self._out_w = self._err_w = None
        self.stdin = self.stdout = self.stderr = None
        if stdin == subprocess.PIPE:
            self._in_r, write_end = os.pipe()
            self.stdin = _open(write_end, "w", **opts)
        if stdout == subprocess.PIPE:
            read_end, self._out_w = os.pipe()
            os.set_blocking(self._out_w, False)
            self.stdout = _open(read_end, "r", **opts)
        elif stdout not in _STREAM_CONSTANTS:
            self._out_w = _file_fd(stdout)
        if stderr == subprocess.PIPE:
            read_end, self._err_w = os.pipe()
            os.set_blocking(self._err_w, False)
            self.stderr = _open(read_end, "r", **opts)
        elif stderr not in _STREAM_CONSTANTS:
            self._err_w = _file_fd(stderr)
        for name, value, fd in (("stdout", stdout, self._out_w),
                                ("stderr", stderr, self._err_w)):
            if value not in _STREAM_CONSTANTS and fd is None:
                raise ValueError(f"{name} must be PIPE, DEVNULL, None, an fd "
                                 "or a file on a relay")
        self._merge_stderr = stderr == subprocess.STDOUT

    # -- Popen API ------------------------------------------------------

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def send_signal(self, sig: int) -> None:
        if self.returncode is not None:
            return
        self._control({"type": "signal", "signal": int(sig)})
        self._finish(-int(sig))

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for stream in (self.stdin, self.stdout, self.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        self.wait()

    # -- stream plumbing -------------------------------------------------

    def _target(self, channel: int) -> Optional[int]:
        if channel == STDOUT or (channel == STDERR and self._merge_stderr):
            return self._out_w
        return self._err_w if channel == STDERR else None

    def _emit(self, channel: int, data: bytes) -> None:
        """Write to the caller's pipe; the fd is only used under the lock
        (``_finish`` may close it from another thread), and a full pipe is
        waited on outside the lock so ``kill()`` never blocks on a slow
        reader."""
        view = memoryview(data)
        while view:
            with self._lock:
                fd = self._target(channel)
                if fd is None:
                    return
                try:
                    view = view[os.write(fd, view):]
                    continue
                except BlockingIOError:
                    pass
                except OSError:
                    return  # the reader closed its end, like a real pipe
            try:
                select.select([], [fd], [], 0.5)
            except (OSError, ValueError):
                pass

    def _finish(self, code: int) -> None:
        with self._lock:
            if self.returncode is None:
                self.returncode = code
            fds, self._out_w, self._err_w = (self._out_w, self._err_w), None, None
        for fd in fds:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._done.set()

    def _submit(self, opcode: int, data: bytes):
        """Schedule a frame on the stream's loop; None once it is closed."""
        loop = self._loop
        if loop is None or self._writer is None or not loop.is_running():
            return None
        coro = self._send(opcode, data)
        try:
            return asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()  # loop already closed: the stream is over
            return None

    def _control(self, message: dict) -> None:
        self._submit(0x01, json.dumps(message).encode("utf-8"))

    async def _send(self, opcode: int, data: bytes) -> None:
        from services.filesystem_service import _ws_send_frame
        writer = self._writer
        if writer is None:
            return
        async with self._send_lock:
            await _ws_send_frame(writer, data, opcode)

    def _stdin_pump(self) -> None:
        if self._in_r is None:
            self._submit(0x01, b'{"type": "stdin_eof"}')
            return
        try:
            while not self._done.is_set():
                ready, _, _ = select.select([self._in_r], [], [], 0.5)
                if not ready:
                    continue
                data = os.read(self._in_r, 65536)
                future = (self._submit(0x01, b'{"type": "stdin_eof"}')
                          if not data else
                          self._submit(0x02, bytes([STDIN]) + data))
                if future is None:
                    return
                future.result(30)
                if not data:
                    return
        except Exception:
            logger.debug("[relay-stdio] stdin pump ended", exc_info=True)
        finally:
            try:
                os.close(self._in_r)
            except OSError:
                pass

    async def serve(self, reader, writer) -> None:
        """Pump the dial-back WebSocket until the command exits."""
        from services.filesystem_service import _ws_recv_frame
        self._loop = asyncio.get_running_loop()
        self._writer = writer
        self._send_lock = asyncio.Lock()
        self._connected.set()
        threading.Thread(target=self._stdin_pump, daemon=True,
                         name="relay-stdio-stdin").start()
        try:
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                if opcode in (None, 0x08):
                    break
                if opcode == 0x02 and payload:
                    self._emit(payload[0], bytes(payload[1:]))
                elif opcode == 0x01:
                    message = json.loads(payload.decode("utf-8"))
                    if message.get("type") == "started":
                        self.pid = int(message.get("pid") or 0)
                    elif message.get("type") == "exit":
                        self._finish(int(message.get("code", _LOST_CODE)))
                        break
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            logger.debug("[relay-stdio] stream lost", exc_info=True)
        finally:
            if self.returncode is None:
                logger.warning("[relay-stdio] %s lost its dial-back stream",
                               " ".join(self.args[:4]))
            self._finish(_LOST_CODE)
            self._writer = None


def launch(backend, exec_args, **popen_kwargs) -> RelayStdioProcess:
    """Start ``docker exec <exec_args>`` on the relay of ``backend``."""
    from core.cli_runtime.docker_backend import RelayRuntimeUnavailable
    runtime = getattr(backend, "runtime", None)
    if runtime is None:
        raise RelayRuntimeUnavailable(
            "relay container has no runtime tunnel for a process stream")
    options, name, command = split_exec_args(exec_args)
    if not name or not command:
        raise ValueError("docker exec without a container and a command")
    options = [o for o in options if o not in _TTY_FLAGS]
    # `-e NAME` takes its value from the Popen environment, as locally.
    source = popen_kwargs.pop("env", None)
    named = pick_env(os.environ if source is None else source,
                     env_names(options))
    popen_kwargs.pop("cwd", None)  # the container's own working directory
    proc = RelayStdioProcess(["docker", "exec", *options, name, *command],
                             **popen_kwargs)
    stream_id = uuid.uuid4().hex
    secret = secrets.token_urlsafe(32)
    _register(stream_id, secret, proc)
    try:
        from services.runtime_stdio_endpoint import ensure_runtime_stdio_route
        ensure_runtime_stdio_route()
        result = backend.run(
            ["exec", "-d", *options, "-e", "PAWFLOW_STDIO_TOKEN", name,
             "python3", DIALBACK, "--url", runtime.stdio_url(stream_id),
             "--", *command],
            timeout=30, env={**named, "PAWFLOW_STDIO_TOKEN": secret}, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"relay exec failed: {(result.stderr or '')[:300]}")
        if not proc._connected.wait(CONNECT_TIMEOUT):
            raise RelayRuntimeUnavailable(
                f"the process in {name} did not connect back through the "
                "relay's runtime tunnel")
    except Exception:
        _unregister(stream_id)
        proc._finish(_LOST_CODE)
        raise
    return proc
