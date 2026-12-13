import os
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from io import BufferedReader
from pathlib import Path
from stat import S_ISREG
from typing import Protocol

import zstandard

from base.agents.history.runtime_locators import MAX_BODY_BATCH, RecordBodyLocator
from base.agents.history.transcript_timeline.record.read import LoadSent
from base.agents.runtime_events.provider_binding_evidence import verify_record_binding_bytes
from base.agents.runtime_events.provider_binding_model import (
    BindingFailure,
    RecordBindingPart,
    RecordBindingRange,
    StagedRecordBindingError,
    StoredBinding,
)
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import InputBindingLocation
from base.lm.harness.codex.transcript.output_evidence import rollout_row_matches_thread
from base.lm.harness.session.evidence.record import file_signature, json_object
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    RecordFile,
    extend_jsonl_anchor,
)


def staged_record_binding_batches(
    path: Path,
    scope: RecordBindingRange,
    locators: Iterable[RecordBodyLocator],
    *,
    max_bytes: int = MAX_BLOCK_BYTES,
    load_sent: LoadSent = lambda _until, _wanted: {},
    input_locations: Sequence[InputBindingLocation] = (),
    require_record_end: bool = False,
) -> Iterator[RecordBindingPart]:
    if not 1 < max_bytes <= MAX_BLOCK_BYTES:
        raise ValueError(f"The staged provider byte budget must be from 2 to {MAX_BLOCK_BYTES}")
    if scope.harness == "antigravity" and not _antigravity_path_matches(path, scope):
        raise StagedRecordBindingError(scope, BindingFailure("wrong_record"))
    if input_locations and scope.harness != "antigravity":
        raise ValueError("Only Antigravity provider history accepts input binding locations")
    source = (
        AntigravityRecordFile(path, committed_inputs=input_locations)
        if scope.harness == "antigravity"
        else RecordFile(path)
    )
    compressed = path.name.endswith(".jsonl.zst")
    if compressed and scope.harness != "codex":
        raise StagedRecordBindingError(scope, BindingFailure("unreadable"))
    try:
        with ExitStack() as stack:
            handle = stack.enter_context(_open_staged(path))
            stamp = file_signature(os.fstat(handle.fileno()))
            source_stamp = source.watch_signature()
            stream = (
                stack.enter_context(
                    BufferedReader(
                        zstandard.ZstdDecompressor(max_window_size=MAX_BLOCK_BYTES).stream_reader(
                            handle, read_across_frames=True
                        )
                    )
                )
                if compressed
                else handle
            )
            scan = _StagedRecord(scope, source, load_sent, max_bytes)
            first = scan.position(stream, seekable=not compressed)
            yield from scan.parts(stream, first, locators)
            if require_record_end and stream.read(1):
                raise StagedRecordBindingError(scope, BindingFailure("unsealed_tail"))
            _check_staged_source(path, handle.fileno(), stamp, source, source_stamp, scope)
    except (OSError, zstandard.ZstdError) as exc:
        raise StagedRecordBindingError(scope, BindingFailure("unreadable")) from exc


def _check_staged_source(
    path: Path,
    fd: int,
    stamp: tuple[int, ...],
    source: RecordFile,
    source_stamp: tuple[int, ...] | None,
    scope: RecordBindingRange,
) -> None:
    if (
        file_signature(os.fstat(fd)) != stamp
        or file_signature(path.lstat()) != stamp
        or source.watch_signature() != source_stamp
    ):
        raise StagedRecordBindingError(scope, BindingFailure("source_changed"))


def _open_staged(path: Path) -> BufferedReader:
    if path.resolve(strict=True) != path.absolute():
        raise OSError("The staged provider path must name a regular file directly")
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    if not S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError("The staged provider path must name a regular file")
    return handle


def _antigravity_path_matches(path: Path, scope: RecordBindingRange) -> bool:
    return (
        path.name in {"transcript_full.jsonl", "transcript.jsonl"}
        and path.parent.name == "logs"
        and path.parent.parent.name == ".system_generated"
        and path.parent.parent.parent.name == scope.session_id
    ) or (path.name == "record.jsonl" and path.parent.parent.name == scope.binding_id.hex)


class _LogicalRecord(Protocol):
    def read(self, size: int, /) -> bytes: ...
    def readline(self, size: int, /) -> bytes: ...
    def seek(self, offset: int, /) -> int: ...


def _read_line(stream: _LogicalRecord, limit: int, scope: RecordBindingRange) -> bytes:
    line = stream.readline(limit + 1)
    if len(line) > limit:
        raise StagedRecordBindingError(scope, BindingFailure("over_budget"))
    if not line:
        raise StagedRecordBindingError(scope, BindingFailure("truncated"))
    if not line.endswith(b"\n"):
        raise StagedRecordBindingError(scope, BindingFailure("boundary"))
    return line


def _row(line: bytes, scope: RecordBindingRange) -> Mapping[str, object]:
    try:
        row = json_object(line)
    except (ValueError, RecursionError) as exc:
        raise StagedRecordBindingError(scope, BindingFailure("unreadable")) from exc
    if (
        scope.harness == "claude_code"
        and row.get("isSidechain") is not True
        and row.get("sessionId", scope.session_id) != scope.session_id
    ):
        raise StagedRecordBindingError(scope, BindingFailure("wrong_record"))
    if scope.harness == "codex" and not rollout_row_matches_thread(row, scope.session_id):
        raise StagedRecordBindingError(scope, BindingFailure("wrong_record"))
    return row


class _LocatorCursor:
    def __init__(self, scope: RecordBindingRange, locators: Iterable[RecordBodyLocator]) -> None:
        self._scope = scope
        self._locators = iter(locators)
        self._next = next(self._locators, None)

    def take_row(self, start: int, end: int) -> tuple[RecordBodyLocator, ...]:
        found: list[RecordBodyLocator] = []
        while self._next is not None and self._next.start < end and len(found) < MAX_BODY_BATCH:
            row = self._next
            if (row.start, row.end) != (start, end):
                raise StagedRecordBindingError(self._scope, BindingFailure("boundary", row.seq))
            self._next = next(self._locators, None)
            if self._next is not None and (self._next.start, self._next.seq) < (row.start, row.seq):
                raise ValueError("Staged provider locators must be ordered by start and seq")
            found.append(row)
        return tuple(found)

    def before(self, end: int) -> bool:
        return self._next is not None and self._next.start < end

    def require_exhausted(self) -> None:
        if self._next is not None:
            raise StagedRecordBindingError(self._scope, BindingFailure("boundary", self._next.seq))


@dataclass(slots=True)
class _Slab:
    floor: int
    start_anchor: str
    data: bytearray = field(default_factory=bytearray)
    locators: list[RecordBodyLocator] = field(default_factory=list)


class _Lookback:
    def __init__(self) -> None:
        self._slabs: deque[_Slab] = deque()
        self._bytes = 0

    def remember(self, slab: _Slab) -> None:
        self._slabs.append(slab)
        self._bytes += len(slab.data)
        while self._bytes > BLOCK_BYTES:
            self._bytes -= len(self._slabs.popleft().data)

    def for_body(self, slab: _Slab, budget: int) -> tuple[_Slab, bytes]:
        carry: list[bytearray] = [slab.data]
        origin = slab
        extent = len(slab.data)
        for earlier in reversed(self._slabs):
            extent += len(earlier.data)
            if extent + bool(earlier.floor) > budget:
                break
            carry.append(earlier.data)
            origin = earlier
        return origin, (b"\n" if origin.floor else b"") + b"".join(reversed(carry))


@dataclass(frozen=True, slots=True)
class _StagedRecord:
    scope: RecordBindingRange
    source: RecordFile
    load_sent: LoadSent
    budget: int

    def position(self, stream: _LogicalRecord, *, seekable: bool) -> bytes:
        if self.scope.harness == "codex":
            first = _read_line(stream, self.budget, self.scope)
            if _row(first, self.scope).get("type") != "session_meta":
                raise StagedRecordBindingError(self.scope, BindingFailure("wrong_record"))
        else:
            first = b""
        floor = self.scope.floor
        if not floor:
            return first
        if seekable:
            _ = stream.seek(floor - 1)
            boundary = stream.read(1)
        else:
            if floor < len(first):
                raise StagedRecordBindingError(self.scope, BindingFailure("boundary"))
            boundary = first[-1:]
            remaining = floor - len(first)
            while remaining:
                chunk = stream.read(min(BLOCK_BYTES, remaining))
                if not chunk:
                    raise StagedRecordBindingError(self.scope, BindingFailure("truncated"))
                remaining -= len(chunk)
                boundary = chunk[-1:]
        if boundary != b"\n":
            raise StagedRecordBindingError(self.scope, BindingFailure("boundary"))
        return b""

    def parts(
        self, stream: _LogicalRecord, first: bytes, locators: Iterable[RecordBodyLocator]
    ) -> Iterator[RecordBindingPart]:
        scope = self.scope
        cursor = _LocatorCursor(scope, locators)
        position, anchor = scope.floor, scope.start_anchor
        slab = _Slab(position, anchor)
        lookback = _Lookback()
        while position < scope.sealed_end:
            limit = self.budget - bool(position)
            line = first or _read_line(stream, limit, scope)
            first = b""
            end = position + len(line)
            if end > scope.sealed_end:
                raise StagedRecordBindingError(scope, BindingFailure("boundary"))
            _ = _row(line, scope)
            rows = cursor.take_row(position, end)
            dense = cursor.before(end)
            if slab.data and self._would_overflow(slab, line, rows, dense=dense):
                yield self._verified_part(slab, position, anchor, lookback)
                lookback.remember(slab)
                slab = _Slab(position, anchor)
            next_anchor = extend_jsonl_anchor(anchor, line)
            if dense:
                yield from self._dense_row(slab, cursor, line, end, next_anchor, rows, lookback)
                lookback.remember(slab)
                slab = _Slab(end, next_anchor)
            else:
                slab.data.extend(line)
                slab.locators.extend(rows)
            position, anchor = end, next_anchor
        if slab.data:
            yield self._verified_part(slab, position, anchor, lookback)
        cursor.require_exhausted()
        if anchor != scope.seal_anchor:
            raise StagedRecordBindingError(scope, BindingFailure("seal_anchor"))

    def _would_overflow(
        self,
        slab: _Slab,
        line: bytes,
        rows: tuple[RecordBodyLocator, ...],
        *,
        dense: bool,
    ) -> bool:
        return (
            dense
            or len(slab.locators) + len(rows) > MAX_BODY_BATCH
            or len(slab.data) + len(line) > min(BLOCK_BYTES, self.budget - bool(slab.floor))
        )

    def _dense_row(
        self,
        slab: _Slab,
        cursor: _LocatorCursor,
        line: bytes,
        end: int,
        anchor: str,
        rows: tuple[RecordBodyLocator, ...],
        lookback: _Lookback,
    ) -> Iterator[RecordBindingPart]:
        slab.data.extend(line)
        while rows:
            slab.locators[:] = rows
            yield self._verified_part(slab, end, anchor, lookback)
            rows = cursor.take_row(slab.floor, end)

    def _verified_part(
        self, slab: _Slab, end: int, anchor: str, lookback: _Lookback
    ) -> RecordBindingPart:
        part = RecordBindingPart(
            floor=slab.floor,
            sealed_end=end,
            start_anchor=slab.start_anchor,
            seal_anchor=anchor,
            locators=tuple(slab.locators),
        )
        if part.locators:
            origin, data = lookback.for_body(slab, self.budget)
            context = part.model_copy(
                update={"floor": origin.floor, "start_anchor": origin.start_anchor}
            )
            binding = StoredBinding(context.body_batch(self.scope), context.start_anchor)
            check = verify_record_binding_bytes(
                data,
                max(0, origin.floor - 1),
                binding,
                source=self.source,
                load_sent=self.load_sent,
            )
            if not check.ok:
                raise StagedRecordBindingError(self.scope, check.failures[0])
        return part
