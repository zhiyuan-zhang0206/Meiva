"""Reads a CLI's record once, and after that only the rows the CLI has added to it."""

from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import BinaryIO, Protocol

from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AnyEntry,
    HumanInput,
    Notice,
    ToolResult,
)
from base.lm.harness.session.transcript.projection import (
    GrowingLedger,
    Projector,
    TurnLedger,
)

# meiva:link docs/decisions/agents/graph/2026-12-24-read-only-what-a-record-added.md

# One call over the bytes of a whole record would hold the interpreter, and the event loop with it.
PIECE_BYTES = 256 * 1024
_TAIL_BYTES = 64 * 1024
# The sessions whose reading is kept; one that was dropped is read from its start again.
_KEPT_SESSIONS = 64


class RecordChangedError(RuntimeError):
    """The record no longer holds the rows that were read from it."""


class _ReadAgainError(Exception):
    """Only a read from the start can decide what a row means."""


def _light(entry: AnyEntry) -> AnyEntry:
    """The entry without text that decides nothing, which the projector would hold on to."""
    match entry:
        case ToolResult():
            return replace(entry, content="")
        case Notice():
            return replace(entry, text="")
        case HumanInput(origin=origin) if origin is not None:
            return replace(entry, origin=replace(origin, text=""))
        case _:
            return entry


class TurnReading:
    """The turns of one record, from its entries in file order, given in pieces.

    It keeps what decides a turn and the inputs it took, and nothing of what was said.
    """

    def __init__(self, keys: tuple[str, ...], wire_id: Callable[[str], str]) -> None:
        self._projector = Projector()
        self._wire_id = wire_id
        self._keys = keys
        self._known: set[str] = set()
        self._wires: set[str] = set()
        self._foreign: set[str] = set()
        self._extended = self._by_text = False
        self._ledger = GrowingLedger()
        self._register(keys)

    def _register(self, keys: Iterable[str]) -> None:
        for key in keys:
            wire = self._wire_id(key)
            self._known.add(key)
            self._wires.add(wire)
            self._projector.register(
                SentInput(key=key, wire_id=wire, text="", parts=(InboundPart(key, ""),))
            )

    def extend(self, keys: tuple[str, ...]) -> bool:
        """Take the inputs known now; False when they can change what was already read."""
        if keys == self._keys:
            return True
        added = [key for key in keys if key not in self._known]
        if (
            self._by_text
            or len(keys) - len(added) != len(self._known)
            or any(self._wire_id(key) in self._foreign for key in added)
        ):
            return False
        self._register(added)
        self._keys, self._extended = keys, True
        return True

    def ours(self, wire_id: str | None) -> bool:
        return wire_id in self._wires

    def take(self, entries: Sequence[AnyEntry]) -> None:
        for entry in entries:
            if isinstance(entry, HumanInput) and entry.record == MAIN_RECORD:
                self._note(entry)
        self._ledger.add(self._projector.feed(map(_light, entries)))

    def _note(self, entry: HumanInput) -> None:
        for wire in (entry.wire_id, *entry.merged_wire_ids):
            if wire is not None and wire not in self._wires:
                self._foreign.add(wire)
        if entry.wire_id is None and entry.origin is None and not entry.text.strip():
            # Matched to the first input still open, so the order of all inputs decides it.
            if self._extended:
                raise _ReadAgainError
            self._by_text = True

    def ledger(self) -> TurnLedger:
        """The turns, if the record ended here."""
        return self._ledger.ledger()


class RecordReader(Protocol):
    def extend(self, keys: tuple[str, ...]) -> bool: ...

    def take(self, start: int, data: bytes) -> None:
        """Read complete rows; `start` is the file offset of the first one."""
        ...


def _pieces(handle: BinaryIO, start: int, size: int) -> Iterator[tuple[int, bytes]]:
    """The complete rows from `start` on. A last row that is still being written is left out."""
    at, want = start, PIECE_BYTES
    while at < size:
        _ = handle.seek(at)
        data = handle.read(min(want, size - at))
        rows = data[: data.rfind(b"\n") + 1]
        if rows:
            yield at, rows
            at, want = at + len(rows), PIECE_BYTES
        elif len(data) < want:
            return
        else:
            want *= 4


@dataclass(frozen=True, slots=True)
class ReadMark:
    """How far a file was read, and what shows that it still begins with what was read.

    A CLI only appends to its record. A row that is removed or changed in length moves all that
    follows, so the bytes before `end` differ. A change of the same length is seen only there.
    """

    info: os.stat_result
    end: int
    tail: bytes

    @classmethod
    def of(cls, info: os.stat_result, end: int, tail: bytes) -> ReadMark:
        return cls(info, end, sha256(tail[-_TAIL_BYTES:]).digest())

    @staticmethod
    def tail_before(handle: BinaryIO, end: int) -> bytes:
        low = max(0, end - _TAIL_BYTES)
        _ = handle.seek(low)
        return handle.read(end - low)

    def may_hold(self, info: os.stat_result) -> bool:
        seen = self.info
        if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino):
            return False
        return info.st_size > seen.st_size or (
            info.st_size == seen.st_size and info.st_mtime_ns == seen.st_mtime_ns
        )

    def tail_if_unchanged(self, handle: BinaryIO, info: os.stat_result) -> bytes | None:
        if not self.may_hold(info):
            return None
        tail = self.tail_before(handle, self.end)
        return tail if sha256(tail).digest() == self.tail else None


@dataclass(slots=True)
class FollowedRecord[R: RecordReader]:
    reader: R
    path: Path
    mark: ReadMark

    def go_on(self, handle: BinaryIO, info: os.stat_result, keys: tuple[str, ...]) -> bool:
        """Read what was added; False, in any doubt, when the record must be read from its start."""
        tail = self.mark.tail_if_unchanged(handle, info)
        if tail is None or not self.reader.extend(keys):
            return False
        try:
            self.mark = _read_rows(self.reader, handle, info, self.mark.end, tail)
        except _ReadAgainError:
            return False
        return True


def _read_rows(
    reader: RecordReader, handle: BinaryIO, info: os.stat_result, end: int, tail: bytes
) -> ReadMark:
    for at, rows in _pieces(handle, end, info.st_size):
        reader.take(at, rows)
        end = at + len(rows)
        tail = (tail + rows)[-_TAIL_BYTES:]
    return ReadMark.of(info, end, tail)


def follow_record[R: RecordReader](
    held: FollowedRecord[R] | None,
    path: Path,
    handle: BinaryIO,
    keys: tuple[str, ...],
    start: Callable[[], R],
) -> FollowedRecord[R]:
    info = os.fstat(handle.fileno())
    if held is not None and held.path == path and held.go_on(handle, info, keys):
        return held
    reader = start()
    return FollowedRecord(reader, path, _read_rows(reader, handle, info, 0, b""))


class KeptReadings[R: RecordReader]:
    """The readings of the sessions used last, for one kind of record.

    A reading is taken out while it is used and put back only when that went well. So a failure,
    or a second reader of the same session, leads to a read from the start.
    """

    def __init__(self, limit: int = _KEPT_SESSIONS) -> None:
        self._limit = limit
        self._kept: OrderedDict[Hashable, FollowedRecord[R]] = OrderedDict()
        self._lock = Lock()

    def take(self, session: Hashable) -> FollowedRecord[R] | None:
        with self._lock:
            return self._kept.pop(session, None)

    def keep(self, session: Hashable, reading: FollowedRecord[R]) -> None:
        with self._lock:
            self._kept[session] = reading
            self._kept.move_to_end(session)
            while len(self._kept) > self._limit:
                _ = self._kept.popitem(last=False)


@dataclass(frozen=True, slots=True)
class Span:
    offset: int
    end: int


class SpanRows:
    """The rows of one span, read again when they are needed. The span read last is kept."""

    def __init__(
        self,
        load: Callable[[Span], bytes],
        decode: Callable[[int, bytes], Sequence[RecordRow]],
    ) -> None:
        self._load, self._decode = load, decode
        self._last: tuple[Span, tuple[RecordRow, ...]] | None = None

    def read(self, span: Span) -> tuple[RecordRow, ...]:
        last = self._last
        if last is not None and last[0] == span:
            return last[1]
        rows = tuple(self._decode(span.offset, self._load(span)))
        if not rows or rows[0].offset != span.offset or rows[-1].end != span.end:
            raise RecordChangedError("The record no longer holds the rows of this turn")
        self._last = (span, rows)
        return rows


def file_span(path: Path, info: os.stat_result) -> Callable[[Span], bytes]:
    """Reads spans of the file that `info` describes, and of no other at the same path."""

    def load(span: Span) -> bytes:
        with path.open("rb") as handle:
            now = os.fstat(handle.fileno())
            if (now.st_dev, now.st_ino) != (info.st_dev, info.st_ino):
                raise RecordChangedError("The record was replaced while it was in use")
            _ = handle.seek(span.offset)
            data = handle.read(span.end - span.offset)
        if len(data) != span.end - span.offset or not data.endswith(b"\n"):
            raise RecordChangedError("The record was cut while it was in use")
        return data

    return load
