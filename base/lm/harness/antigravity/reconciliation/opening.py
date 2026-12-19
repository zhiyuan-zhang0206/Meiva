from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from base.host.atomic_io import write_text_atomic
from base.lm.harness.antigravity.transcript.snapshot import (
    PrefixReader,
    read_startup_prefix,
    transcript_path,
)
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.evidence.fork import (
    CloneEvidence,
    CloneJournal,
    CloneUnknownError,
    ContextCut,
    EffectFloor,
    bounded_record,
    digest,
    object_rows,
)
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
    def __init__(self) -> None:
        self._task: asyncio.Task[Exception | None] | None = None

    async def run(self, close: Callable[[], Awaitable[None]]) -> None:
        async with asyncio.TaskGroup() as group:
            if self._task is None:
                self._task = group.create_task(_capture_failure(close()))
            error = await _join_cleanup(self._task)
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
        install: Callable[
            [AgyTransport, str, RecordPrefix | None, CloneEvidence | None], Awaitable[None]
        ],
        retire: Callable[[AgyTransport], Awaitable[None]],
        fork: Callable[[AgyTransport], Awaitable[CloneEvidence]] | None = None,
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
                    fork=fork,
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
        install: Callable[
            [AgyTransport, str, RecordPrefix | None, CloneEvidence | None], Awaitable[None]
        ],
        retire: Callable[[AgyTransport], Awaitable[None]],
        fork: Callable[[AgyTransport], Awaitable[CloneEvidence]] | None = None,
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
            evidence = None
            if fork is not None:
                evidence = await fork(transport)
                session_id = evidence.context.child_session_id
            else:
                session_id = await transport.open_session(resume=resume)
            if prefix is None:
                prefix = await read_startup_prefix(self._read, session_id, self._home)
            check()
            await install(transport, session_id, prefix, evidence)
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


class _ForkReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    child: str
    version: str


def _verify_transcript(
    home: Path | None, origin: SessionRecord, receipt: _ForkReceipt
) -> CloneEvidence:
    path = transcript_path(receipt.child, home=home)
    if path is None:
        raise CloneUnknownError("clone_unknown: Antigravity fork produced no child transcript")
    data = bounded_record(path)
    if data and not data.endswith(b"\n"):
        raise CloneUnknownError("clone_unknown: incomplete Antigravity child transcript")
    _ = object_rows(data)
    return CloneEvidence(
        context=ContextCut(
            source_session_id=origin.session_id,
            child_session_id=receipt.child,
            provider_version=f"agy/{receipt.version}",
            history_digest=digest(data),
            inherited_ids=(),
        ),
        effect_floor=EffectFloor(source=str(path), end=len(data), anchor_digest=digest(data)),
    )


async def clone_agy(
    journal: CloneJournal,
    home: Path | None,
    origin: SessionRecord,
    transport: AgyTransport,
) -> CloneEvidence:
    _ = await transport.initialize()
    version = transport.require_fork()
    reserved = await asyncio.to_thread(journal.reserve)
    sealed = await asyncio.to_thread(journal.recover)
    if sealed is not None:
        return sealed
    receipt_path = journal.directory / "agy-receipt.json"
    if reserved:
        try:
            child = await transport.fork_session(source=origin.session_id)
        except Exception as exc:
            raise CloneUnknownError(
                f"clone_unknown: Antigravity fork was not verified: {exc}"
            ) from exc
        receipt = _ForkReceipt(child=child, version=version)
        await asyncio.to_thread(
            write_text_atomic, receipt_path, receipt.model_dump_json(), sync_parent=True
        )
    else:
        try:
            receipt = _ForkReceipt.model_validate_json(
                await asyncio.to_thread(receipt_path.read_bytes)
            )
        except FileNotFoundError as exc:
            raise CloneUnknownError(
                "clone_unknown: no receipt for the original Antigravity clone"
            ) from exc
    evidence = await asyncio.to_thread(_verify_transcript, home, origin, receipt)
    await asyncio.to_thread(journal.seal, evidence)
    return evidence
