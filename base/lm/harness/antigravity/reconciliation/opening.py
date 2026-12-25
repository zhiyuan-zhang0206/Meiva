from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from base.lm.harness.antigravity.transcript.snapshot import (
    PrefixReader,
    read_startup_prefix,
)
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.transcript.record_file import RecordPrefix


async def _join_cleanup[T](work: asyncio.Future[T]) -> T:
    cancelled: asyncio.CancelledError | None = None
    while not work.done():
        try:
            _, _ = await asyncio.wait((work,))
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = work.result()
    if cancelled is not None:
        raise cancelled
    return result


async def _capture_failure[T](work: Awaitable[T]) -> T | Exception:
    try:
        return await work
    except Exception as exc:
        return exc


class SessionCleanup:
    """Runs a cleanup until it succeeds once. Callers join the attempt in progress; the next call
    after a failed attempt starts another."""

    def __init__(self) -> None:
        self._task: asyncio.Task[Exception | None] | None = None

    async def _attempt(self, close: Callable[[], Awaitable[None]]) -> Exception | None:
        error = await _capture_failure(close())
        if error is not None:
            self._task = None
        return error

    async def run(self, close: Callable[[], Awaitable[None]]) -> None:
        async with asyncio.TaskGroup() as group:
            task = self._task
            if task is None:
                task = self._task = group.create_task(self._attempt(close))
            error = await _join_cleanup(task)
        if error is not None:
            raise error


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
        install: Callable[[AgyTransport, str, RecordPrefix | None], Awaitable[None]],
        retire: Callable[[AgyTransport], Awaitable[None]],
        fork_from: str | None = None,
    ) -> AgyTransport:
        if self._task is not None:
            raise RuntimeError("session is already opening")

        async def open_peer() -> AgyTransport | Exception:
            return await _capture_failure(
                self._open(
                    resume,
                    agent_id=agent_id,
                    current=current,
                    install=install,
                    retire=retire,
                    fork_from=fork_from,
                )
            )

        try:
            async with asyncio.TaskGroup() as group:
                self._task = group.create_task(open_peer())
                try:
                    result = await asyncio.shield(self._task)
                except asyncio.CancelledError:
                    error = await self._cancel_and_join()
                    if error is None:
                        raise
                    result = error
        except asyncio.CancelledError:
            if not current():
                raise SessionClosedError("session closed during ACP startup") from None
            raise
        finally:
            self._task = None
        if isinstance(result, Exception):
            raise result
        if not current():
            raise SessionClosedError("session closed during ACP startup")
        return result

    async def _open(
        self,
        resume: str | None,
        *,
        agent_id: int | None,
        current: Callable[[], bool],
        install: Callable[[AgyTransport, str, RecordPrefix | None], Awaitable[None]],
        retire: Callable[[AgyTransport], Awaitable[None]],
        fork_from: str | None = None,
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
            if fork_from is not None:
                session_id = await transport.fork_session(source=fork_from)
            else:
                session_id = await transport.open_session(resume=resume)
            if prefix is None:
                prefix = await read_startup_prefix(self._read, session_id, self._home)
            check()
            await install(transport, session_id, prefix)
        except BaseException:
            await retire(transport)
            raise
        return transport

    async def close(self) -> None:
        if (error := await self._cancel_and_join()) is not None:
            raise error

    async def _cancel_and_join(self) -> Exception | None:
        if (task := self._task) is None:
            return None
        if not task.cancelling():
            _ = task.cancel()
        [result] = await _join_cleanup(asyncio.gather(task, return_exceptions=True))
        return result if isinstance(result, Exception) else None
