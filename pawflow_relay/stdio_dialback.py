"""Run a command in a relay-hosted CLI container and bridge its stdio back.

Started by PawFlow with ``docker exec -d`` (docs/RELAY_CLI_EXECUTION_PLAN.md,
section 7):

    python3 /opt/pawflow/pawflow_relay/stdio_dialback.py \
        --url wss://pawflow-runtime:19995/ws/runtime-stdio/<id> -- <command...>

The stream secret comes from ``PAWFLOW_STDIO_TOKEN`` and is removed from
the command's environment. Frames: binary, first byte 0 stdin (from
PawFlow), 1 stdout, 2 stderr; text JSON control: ``started {pid}`` and
``exit {code}`` to PawFlow, ``stdin_eof`` and ``signal {signal}`` from it.
The command runs in its own session; a signal goes to its process group.
When PawFlow goes away the command is killed: nothing outlives its owner.
"""

from __future__ import annotations

import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse  # noqa: E402
import json  # noqa: E402
import signal  # noqa: E402
import subprocess  # nosec B404 - running the command is this agent's job.  # noqa: E402
import threading  # noqa: E402

from pawflow_relay._relay_ws_proto import encode_masked_frame, read_ws_frame  # noqa: E402

STDIN, STDOUT, STDERR = 0, 1, 2
_DRAIN_AFTER_EXIT = 2.0


def _log(text: str) -> None:
    sys.stderr.write(f"[stdio-dialback] {text}\n")
    sys.stderr.flush()


class Bridge:
    def __init__(self, sock, child):
        self.sock = sock
        self.child = child
        self.lock = threading.Lock()

    def send(self, opcode: int, payload: bytes) -> None:
        with self.lock:
            self.sock.sendall(encode_masked_frame(opcode, payload))

    def control(self, message: dict) -> None:
        try:
            self.send(0x01, json.dumps(message).encode("utf-8"))
        except OSError:
            pass

    def pump(self, stream, channel: int) -> None:
        try:
            while True:
                data = os.read(stream.fileno(), 65536)
                if not data:
                    break
                self.send(0x02, bytes([channel]) + data)
        except OSError:
            pass

    def signal(self, sig: int) -> None:
        if self.child.poll() is not None:
            return
        try:
            os.killpg(self.child.pid, sig)
        except (ProcessLookupError, PermissionError):
            try:
                self.child.send_signal(sig)
            except OSError:
                pass

    def _write_stdin(self, data: bytes) -> None:
        try:
            self.child.stdin.write(data)
            self.child.stdin.flush()
        except (OSError, ValueError):
            pass  # the command closed its stdin

    def receive(self) -> None:
        try:
            while True:
                frame = read_ws_frame(self.sock)
                if frame is None or frame.op == 0x08:
                    break
                if frame.op == 0x02 and frame.payload[:1] == bytes([STDIN]):
                    self._write_stdin(frame.payload[1:])
                elif frame.op == 0x01:
                    message = json.loads(frame.payload.decode("utf-8"))
                    if message.get("type") == "stdin_eof":
                        try:
                            self.child.stdin.close()
                        except OSError:
                            pass
                    elif message.get("type") == "signal":
                        self.signal(int(message.get("signal") or signal.SIGKILL))
        except (OSError, ValueError) as exc:
            _log(f"connection lost: {exc}")
        # PawFlow is gone (or the stream ended): never leave the command behind.
        self.signal(signal.SIGKILL)


def run(url: str, token: str, command: list) -> int:
    from pawflow_relay.runtime_fs_mount import open_websocket
    return bridge_command(open_websocket(url, token), command)


def bridge_command(sock, command: list) -> int:
    """Run ``command`` and bridge it over the registered WebSocket ``sock``."""
    try:
        child = subprocess.Popen(  # nosec B603 - argv given by PawFlow, no shell.
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        sock.sendall(encode_masked_frame(0x02, bytes([STDERR]) + f"{exc}\n".encode()))
        sock.sendall(encode_masked_frame(0x01, json.dumps(
            {"type": "exit", "code": 127}).encode()))
        sock.close()
        return 127
    bridge = Bridge(sock, child)
    bridge.control({"type": "started", "pid": child.pid})
    pumps = [threading.Thread(target=bridge.pump, args=(child.stdout, STDOUT), daemon=True),
             threading.Thread(target=bridge.pump, args=(child.stderr, STDERR), daemon=True)]
    for thread in pumps:
        thread.start()
    threading.Thread(target=bridge.receive, daemon=True).start()
    code = child.wait()
    for thread in pumps:
        # A grandchild may keep the pipes open; the exit status still goes.
        thread.join(_DRAIN_AFTER_EXIT)
    bridge.control({"type": "exit", "code": code})
    try:
        sock.close()
    except OSError:
        pass
    return code


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        _log("usage: stdio_dialback.py --url URL -- COMMAND...")
        return 2
    split = argv.index("--")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", required=True)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1:]
    token = os.environ.pop("PAWFLOW_STDIO_TOKEN", "")
    if not token or not command:
        _log("PAWFLOW_STDIO_TOKEN and a command are required")
        return 2
    try:
        return run(args.url, token, command)
    except Exception as exc:
        _log(f"failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
