from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from base.lm.harness.antigravity.transcript.snapshot import PrefixReader, read_startup_prefix
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.transcript.record_file import RecordPrefix


# meiva:link base/lm/harness/antigravity/docs/antigravity.md
class AgyOpening:
    def __init__(
        self, factory: Callable[[], AgyTransport], home: Path | None, read: PrefixReader
    ) -> None:
        self._factory = factory
        self._home = home
        self._read = read
        self._task: asyncio.Task[AgyTransport | Exception] | None = None

    @property
    def active(self) -> bool:
        return self._task is not None

    async def run(
        self,
        resume: str | None,
        *,
        agent_id: int | None,
        current: Callable[[], bool],
        install: Callable[[AgyTransport, str, RecordPrefix | None], None],
        retire: Callable[[AgyTransport], Awaitable[None]],
    ) -> AgyTransport:
        if self._task is not None:
            raise RuntimeError("session is already opening")

        async def open_peer() -> AgyTransport | Exception:
            try:
                return await self._open(
                    resume, agent_id=agent_id, current=current, install=install, retire=retire
                )
            except Exception as exc:
                return exc

        try:
            async with asyncio.TaskGroup() as group:
                self._task = group.create_task(open_peer())
                result = await asyncio.shield(self._task)
        except asyncio.CancelledError:
            if not current():
                raise SessionClosedError("session closed during ACP startup") from None
            raise
        finally:
            self._task = None
        if isinstance(result, Exception):
            raise result
        return result

    async def _open(
        self,
        resume: str | None,
        *,
        agent_id: int | None,
        current: Callable[[], bool],
        install: Callable[[AgyTransport, str, RecordPrefix | None], None],
        retire: Callable[[AgyTransport], Awaitable[None]],
    ) -> AgyTransport:
        def check() -> None:
            if not current():
                raise SessionClosedError("session closed during ACP startup")

        transport = self._factory()
        try:
            prefix = await read_startup_prefix(self._read, resume, self._home) if resume else None
            check()
            await transport.start(agent_id=agent_id)
            check()
            session_id = await transport.open_session(resume=resume)
            if prefix is None:
                prefix = await read_startup_prefix(self._read, session_id, self._home)
            check()
        except BaseException:
            await retire(transport)
            raise
        install(transport, session_id, prefix)
        return transport

    async def close(self) -> None:
        if (task := self._task) is None:
            return
        if not task.cancelling():
            _ = task.cancel()
        [result] = await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        if isinstance(result, Exception):
            raise result
