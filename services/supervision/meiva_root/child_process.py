# meiva:link services/supervision/meiva_root/docs/closure.md
from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

from base.native_process.process_control import wait_for_exit_notification


class ChildProcess(Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...

    def kill(self) -> None: ...


type ChildSpawn = Callable[..., Awaitable[ChildProcess]]


class _PopenChild:
    def __init__(self, process: subprocess.Popen[bytes], poll_s: float) -> None:
        self._process = process
        self._poll_s = poll_s

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    async def wait(self) -> int:
        if self._process.returncode is None:
            await wait_for_exit_notification(self.pid)
        while (code := self._process.poll()) is None:
            await asyncio.sleep(self._poll_s)
        return code

    def kill(self) -> None:
        self._process.kill()


async def spawn_child(
    *argv: str,
    stdin: int,
    stdout: int,
    stderr: int,
    env: Mapping[str, str],
    close_fds: bool,
    process_group: int,
    poll_s: float,
) -> ChildProcess:
    process = subprocess.Popen(  # noqa: S603
        argv,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        env=env,
        close_fds=close_fds,
        process_group=process_group,
    )
    return _PopenChild(process, poll_s)
