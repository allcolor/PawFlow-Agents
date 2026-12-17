"""ACP agent process in a relay-hosted container (dial-back stream).

``AcpProcessSession`` spawns the agent as a local asyncio subprocess. For a
service with ``cli_execution_relay`` the agent runs in a container on the
relay host instead (docs/RELAY_CLI_EXECUTION_PLAN.md): ``relay_launch``
returns a ``core.cli_runtime.relay_stdio.RelayStdioProcess`` whose stdin and
stdout are real OS pipes, wrapped here as asyncio streams for the SDK
connection. Shutdown mirrors the SDK's: close stdin, wait, then terminate
and kill.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable, Mapping
from typing import Any

from acp import connect_to_agent

from core.acp.client_adapter import AcpClientAdapter
from core.acp.process_session import AcpProcessSession

_STREAM_LIMIT = 2 ** 16  # asyncio's subprocess default, as the SDK uses


class _RelayProcess:
    """The asyncio-process surface ``AcpProcessSession`` uses."""

    def __init__(self, proc: Any) -> None:
        self._proc = proc

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def wait(self) -> int:
        while self._proc.poll() is None:
            await asyncio.sleep(0.1)
        return self._proc.returncode

    def kill(self) -> None:
        self._proc.kill()

    def terminate(self) -> None:
        self._proc.terminate()


class RelayAcpProcessSession(AcpProcessSession):
    """``AcpProcessSession`` over a relay stream when ``relay_launch`` is set."""

    def __init__(self, *args: Any,
                 relay_launch: Callable[[Mapping[str, str]], Any] | None = None,
                 **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._relay_launch = relay_launch

    async def _run_process(self, adapter: AcpClientAdapter, generation: int,
                           stop_event: asyncio.Event,
                           transport_kwargs: Mapping[str, Any]) -> None:
        if self._relay_launch is None:
            await super()._run_process(adapter, generation, stop_event,
                                       transport_kwargs)
            return
        env = {**os.environ, **self.env} if self.env is not None else dict(os.environ)
        proc = await asyncio.to_thread(self._relay_launch, env)
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=_STREAM_LIMIT)
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), proc.stdout)
        transport, protocol = await loop.connect_write_pipe(
            lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()),
            proc.stdin)
        writer = asyncio.StreamWriter(transport, protocol, None, loop)
        process = _RelayProcess(proc)
        connection = connect_to_agent(adapter, writer, reader)
        try:
            await self._serve(adapter, generation, stop_event, connection, process)
        finally:
            with contextlib.suppress(Exception):
                await connection.close()
            with contextlib.suppress(Exception):
                writer.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=self._shutdown_timeout)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(),
                                           timeout=self._shutdown_timeout)
                except asyncio.TimeoutError:
                    process.kill()
