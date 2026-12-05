from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.acp import Evidence, planner_block_key
from base.lm.harness.antigravity.transcript.input_store import bind_inputs
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix

PrefixReader = Callable[[str, Path | None, Event], RecordPrefix | None]


def projected_block_key(offsets: Sequence[int], evidence: Evidence | None) -> str | None:
    if evidence is None:
        return None
    row, field, ordinal = evidence
    return planner_block_key(offsets[row], field, ordinal)


def planner_reply_offset(block: str) -> int | None:
    prefix, _, offset = block.partition(":")
    if prefix == "agy" and offset.isascii() and offset.isdecimal() and len(offset) < 19:
        value = int(offset)
        if block == planner_block_key(value, "content"):
            return value
    return None


async def read_startup_prefix(
    read: PrefixReader, session_id: str, home: Path | None
) -> RecordPrefix | None:
    started, cancelled = Event(), Event()

    def scan() -> RecordPrefix | None:
        started.set()
        return None if cancelled.is_set() else read(session_id, home, cancelled)

    async with asyncio.TaskGroup() as group:
        worker = group.create_task(asyncio.to_thread(scan))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            if not started.is_set():
                _ = worker.cancel()
            _ = await asyncio.gather(worker, return_exceptions=True)
            raise
        finally:
            cancelled.set()


def transcript_path(conversation_id: str, *, home: Path | None = None) -> Path | None:
    log_dir = (
        resolve_user_home(home)
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
    )
    for filename in ("transcript_full.jsonl", "transcript.jsonl"):
        path = log_dir / filename
        if path.is_file():
            return path
    return None


@dataclass(frozen=True, slots=True)
class TranscriptSnapshot:
    rows: list[dict[str, object]]
    offsets: tuple[int, ...]
    fresh: tuple[Path, Mapping[int, str]] | None = None
    file_id: tuple[int, int] | None = None
    matches_prefix: bool = False

    @classmethod
    def for_session(cls, session_id: str | None, *, home: Path | None) -> TranscriptSnapshot:
        return cls.read(transcript_path(session_id, home=home) if session_id else None)

    @staticmethod
    def count_prefix(session_id: str, home: Path | None, cancelled: Event) -> RecordPrefix | None:
        if cancelled.is_set():
            return None
        path = transcript_path(session_id, home=home)
        try:
            return RecordFile(path).count_prefix(cancelled=cancelled) if path is not None else None
        except OSError:
            return None

    @classmethod
    def read(cls, path: Path | None, *, prefix: RecordPrefix | None = None) -> TranscriptSnapshot:
        if path is None:
            return cls([], ())
        try:
            block = RecordFile(path).rows_after(0, prefix=prefix)
        except OSError:
            return cls([], ())
        rows, fresh = bind_inputs(path, block.rows)
        return cls(
            rows,
            tuple(record.offset for record in block.rows),
            fresh,
            block.file_id,
            block.matches_prefix,
        )
