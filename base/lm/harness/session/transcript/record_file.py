from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
from io import BufferedReader, FileIO
from os import fstat
from pathlib import Path

import zstandard

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.entries import Anomaly
from base.lm.harness.session.transcript.position import Position as Position
from base.lm.harness.session.transcript.position import RawRow as RawRow
from base.lm.harness.session.transcript.position import iter_rows_after
from base.lm.harness.session.transcript.position import rows_after as rows_after

# meiva:note
# The time a row says it was written, as an aware datetime, or None when it says none that can be read.
from base.lm.harness.session.transcript.position import stamp_of as stamp_of
from base.lm.harness.session.transcript.projection import REPORTED_LIMIT, RecentSet
from base.lm.harness.session.transcript.scrub import scrub as scrub
from base.log import logger


def normalized_stamp(value: object, name: str) -> str | None:
    if value is None:
        return None
    parsed = stamp_of(value)
    if parsed is None:
        raise ValueError(f"Invalid {name} timestamp")
    return parsed.astimezone(UTC).isoformat()


# meiva:note
# A harness CLI's own record file read in bounded pieces, whatever the CLI is (Claude Code's transcript and Codex's
# rollout are both JSON lines that only grow). A row's identity is its byte offset in the file (the file only grows,
# so an offset is stable, ordered and the same however the row was reached). Reads are bounded (a block before a
# line boundary, a block forward from one, or the rows appended since an offset). A row that cannot be decoded is
# skipped: the file is the CLI's own and its rows are never repaired here. What a row means and where the file lives
# are each harness's own (`claude/transcript/window.py`, `codex/transcript/window.py`).
# meiva:link base/lm/harness/docs/transcript-projection.md

BLOCK_BYTES = 256 * 1024
MAX_BLOCK_BYTES = 16 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_STREAM_CHUNK_BYTES = 256 * 1024
_LARGE_LINE_RESET_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class FileRow:
    offset: int
    end: int
    row: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class Block:
    start: int
    end: int
    rows: tuple[FileRow, ...]
    file_id: tuple[int, int] | None = None
    matches_prefix: bool = False


@dataclass(frozen=True, slots=True)
class RecordPrefix:
    file_id: tuple[int, int]
    end: int
    count: int
    sha256: bytes


@dataclass(frozen=True, slots=True)
class StreamResult:
    start: int
    end: int
    file_id: tuple[int, int]
    matches_prefix: bool = False
    last_row_span: tuple[int, int] | None = None
    last_row_sha256: bytes = b""


class RecordReadBudgetError(ValueError):
    pass


def decode_zstd_record(data: bytes, max_bytes: int) -> bytes:
    size = zstandard.frame_content_size(data)
    if size < 0:
        raise zstandard.ZstdError("The cold rollout lacks a pledged decoded size")
    if size > max_bytes:
        raise RecordReadBudgetError("The decoded record exceeds the read budget")
    return zstandard.ZstdDecompressor().decompress(data, allow_extra_data=False)


class RecordFile:
    def __init__(self, path: Path) -> None:
        self._path = path

    # meiva:note
    # Item IDs name row starts. An inclusive lookup must find the complete
    # newline-terminated row here, where byte offsets have their meaning.
    # meiva:link base/lm/harness/docs/transcript-projection.md
    def row_at(self, offset: int) -> FileRow | None:
        if offset < 0:
            return None
        with self._path.open("rb") as handle:
            size = fstat(handle.fileno()).st_size
            if offset >= size:
                return None
            if offset > 0:
                _ = handle.seek(offset - 1)
                if handle.read(1) != b"\n":
                    return None
            _ = handle.seek(offset)
            buf = bytearray()
            remaining = MAX_BLOCK_BYTES
            while remaining > 0:
                data = handle.read(min(_CHUNK_BYTES, remaining))
                if not data:
                    return None
                newline = data.find(b"\n")
                if newline >= 0:
                    buf.extend(data[:newline])
                    raw = _decode_line(buf)
                    if raw is None:
                        return None
                    return FileRow(offset, offset + len(buf) + 1, raw)
                buf.extend(data)
                remaining -= len(data)
        return None

    def span_matches_sha256(self, offset: int, end: int, expected: bytes) -> bool:
        with self._path.open("rb") as handle:
            size = fstat(handle.fileno()).st_size
            if offset < 0 or end <= offset or end > size:
                return False
            if offset > 0:
                _ = handle.seek(offset - 1)
                if handle.read(1) != b"\n":
                    return False
            return _sha256_span(handle, offset, end) == expected

    def watch_signature(self) -> tuple[int, ...] | None:
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def size(self) -> int:
        return self._path.stat().st_size

    # meiva:note
    # The end of the last complete line: a row the CLI is still writing is not read.
    def complete_end(self) -> int:
        with self._path.open("rb") as handle:
            return self._complete_end(handle, fstat(handle.fileno()).st_size)

    def _complete_end(
        self, handle: BufferedReader, position: int, cancelled: threading.Event | None = None
    ) -> int:
        while position > 0 and (cancelled is None or not cancelled.is_set()):
            low = max(0, position - _CHUNK_BYTES)
            data = self._read_from(handle, low, position)
            cut = data.rfind(b"\n")
            if cut >= 0:
                return low + cut + 1
            position = low
        return 0

    # meiva:note
    # The rows in the block of about `want` bytes that ends at `end` (a line boundary): the block starts at the
    # first line boundary inside it, widened while one row is longer than the block (up to `MAX_BLOCK_BYTES`, past which the
    # block is empty and the window ends before that row). `start == 0` means the file's first row is in it.
    def rows_before(self, end: int, want: int = BLOCK_BYTES) -> Block:
        low = max(0, end - want)
        while True:
            data = self._read(max(0, low - 1), end)
            first = max(0, low - 1)
            if low == 0:
                start = 0
            elif data[:1] == b"\n":
                data, start = data[1:], low
            else:
                cut = data.find(b"\n")
                if cut < 0 or first + cut + 1 >= end:
                    if low <= 0 or end - low >= MAX_BLOCK_BYTES:
                        return Block(end, end, ())
                    low = max(0, low - max(want, end - low))
                    continue
                data, start = data[cut + 1 :], first + cut + 1
            break
        return Block(start, end, decoded_rows(start, data))

    def _read(self, low: int, end: int) -> bytes:
        with self._path.open("rb") as handle:
            return self._read_from(handle, low, end)

    def _read_from(self, handle: BufferedReader | FileIO, low: int, end: int) -> bytes:
        _ = handle.seek(low)
        return handle.read(end - low)

    # meiva:note
    # A bounded forward block starts at a verified row end. A clipped final
    # line stays outside the projection and is not an end-of-source claim.
    # meiva:link base/lm/harness/docs/transcript-projection.md
    def rows_forward(self, start: int, want: int = BLOCK_BYTES) -> Block:
        end = min(self.size(), start + want)
        if end <= start:
            return Block(start, start, ())
        data = self._read(start, end)
        cut = data.rfind(b"\n")
        if cut < 0:
            return Block(start, start, ())
        data = data[: cut + 1]
        return Block(start, start + len(data), decoded_rows(start, data))

    def row_count(self, *, cancelled: threading.Event | None = None) -> int:
        prefix = self.count_prefix(cancelled=cancelled)
        return prefix.count if prefix is not None else 0

    def count_prefix(self, *, cancelled: threading.Event | None = None) -> RecordPrefix | None:
        with self._path.open("rb") as handle:
            stat = fstat(handle.fileno())
            complete = self._complete_end(handle, stat.st_size, cancelled)
            _ = handle.seek(0)
            end, count, digest = _count_complete_rows(handle.readline, complete, cancelled)
        if cancelled is not None and cancelled.is_set():
            return None
        return RecordPrefix((stat.st_dev, stat.st_ino), end, count, digest)

    def stream_rows_after(
        self,
        start: int,
        *,
        on_row: Callable[[FileRow], None],
        end_limit: int | None = None,
        max_bytes: int | None = None,
        max_row_bytes: int | None = None,
        prefix: RecordPrefix | None = None,
        hash_last_row: bool = False,
    ) -> StreamResult:
        with self._path.open("rb") as handle:
            stat = fstat(handle.fileno())
            file_id = (stat.st_dev, stat.st_ino)
            limit = stat.st_size if end_limit is None else min(stat.st_size, end_limit)
            if limit <= start:
                matches_prefix = (
                    prefix is not None
                    and start == 0
                    and prefix.end == 0
                    and sha256(b"").digest() == prefix.sha256
                )
                return StreamResult(start, start, file_id, matches_prefix)
            end, last_span, prefix_digest, prefix_fed = _stream_lines(
                handle,
                start,
                limit,
                on_row=on_row,
                max_bytes=max_bytes,
                max_row_bytes=max_row_bytes,
                prefix=prefix,
            )
            last_digest = (
                _sha256_span(handle, last_span[0], last_span[1])
                if hash_last_row and last_span is not None
                else b""
            )
        matches_prefix = (
            prefix is not None
            and start == 0
            and prefix.end <= end
            and prefix_fed == prefix.end
            and prefix_digest == prefix.sha256
        )
        return StreamResult(start, end, file_id, matches_prefix, last_span, last_digest)

    def rows_after(self, start: int, *, prefix: RecordPrefix | None = None) -> Block:
        rows: list[FileRow] = []
        result = self.stream_rows_after(start, on_row=rows.append, prefix=prefix)
        return Block(result.start, result.end, tuple(rows), result.file_id, result.matches_prefix)


def _decode_line(line: bytes | bytearray) -> Mapping[str, object] | None:
    if not line.strip():
        return None
    try:
        text = line.decode("utf-8")
        raw = object_of(json.loads, text)
    except (UnicodeDecodeError, RecursionError, ValueError):
        return None
    if not is_object_dict(raw):
        return None
    _ = scrub(raw)
    return raw


def _sha256_span(handle: BufferedReader, offset: int, end: int) -> bytes:
    _ = handle.seek(offset)
    digest = sha256()
    remaining = end - offset
    while remaining > 0:
        chunk = handle.read(min(_CHUNK_BYTES, remaining))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.digest()


def _check_row_budget(line_len: int, max_row_bytes: int | None) -> None:
    if max_row_bytes is not None and line_len > max_row_bytes:
        raise RecordReadBudgetError("A transcript row exceeds the read budget")


def _emit_line(
    line: bytes | bytearray,
    start: int,
    end: int,
    on_row: Callable[[FileRow], None],
) -> tuple[int, int] | None:
    row_data = _decode_line(line)
    if row_data is None:
        return None
    on_row(FileRow(start, end, row_data))
    return (start, end)


def _reset_pending(pending: bytearray) -> bytearray:
    if len(pending) >= _LARGE_LINE_RESET_BYTES:
        return bytearray()
    pending.clear()
    return pending


def _emit_pending(
    pending: bytearray,
    line_start: int,
    line_end: int,
    max_row_bytes: int | None,
    on_row: Callable[[FileRow], None],
) -> tuple[tuple[int, int] | None, bytearray]:
    _check_row_budget(len(pending) + 1, max_row_bytes)
    row_data = _decode_line(pending)
    fresh = _reset_pending(pending)
    if row_data is None:
        return None, fresh
    on_row(FileRow(line_start, line_end, row_data))
    return (line_start, line_end), fresh


def _update_prefix(
    update: Callable[[memoryview], object] | None,
    prefix: RecordPrefix | None,
    fed: int,
    chunk: bytes,
) -> int:
    if update is None or prefix is None or fed >= prefix.end:
        return fed
    take = min(len(chunk), prefix.end - fed)
    _ = update(memoryview(chunk)[:take])
    return fed + take


def _consume_chunk(
    chunk: bytes,
    *,
    pending: bytearray,
    chunk_base: int,
    line_start: int,
    last_line_end: int,
    last_span: tuple[int, int] | None,
    start: int,
    max_bytes: int | None,
    max_row_bytes: int | None,
    on_row: Callable[[FileRow], None],
) -> tuple[bytearray, int, int, tuple[int, int] | None, bool]:
    cursor = 0
    while (newline := chunk.find(b"\n", cursor)) >= 0:
        line_end = chunk_base + newline + 1
        if pending:
            pending.extend(chunk[cursor:newline])
            emitted, pending = _emit_pending(pending, line_start, line_end, max_row_bytes, on_row)
        else:
            piece = chunk[cursor:newline]
            _check_row_budget(len(piece) + 1, max_row_bytes)
            emitted = _emit_line(piece, line_start, line_end, on_row)
        if emitted is not None:
            last_span = emitted
        last_line_end = line_end
        cursor = newline + 1
        line_start = line_end
        if max_bytes is not None and last_line_end - start >= max_bytes:
            return pending, line_start, last_line_end, last_span, True
    next_base = chunk_base + len(chunk)
    if max_bytes is not None and last_line_end > start and next_base - start >= max_bytes:
        return pending, line_start, last_line_end, last_span, True
    if cursor < len(chunk):
        pending.extend(chunk[cursor:])
        _check_row_budget(len(pending) + 1, max_row_bytes)
    return pending, line_start, last_line_end, last_span, False


def _stream_lines(
    handle: BufferedReader,
    start: int,
    limit: int,
    *,
    on_row: Callable[[FileRow], None],
    max_bytes: int | None,
    max_row_bytes: int | None,
    prefix: RecordPrefix | None,
) -> tuple[int, tuple[int, int] | None, bytes, int]:
    _ = handle.seek(start)
    pending = bytearray()
    chunk_base = line_start = last_line_end = start
    last_span: tuple[int, int] | None = None
    prefix_hasher = sha256() if prefix is not None and start == 0 else None
    prefix_fed = 0
    remaining = limit - start
    while remaining > 0:
        chunk = handle.read(min(_STREAM_CHUNK_BYTES, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        prefix_fed = _update_prefix(
            prefix_hasher.update if prefix_hasher is not None else None, prefix, prefix_fed, chunk
        )
        pending, line_start, last_line_end, last_span, stop = _consume_chunk(
            chunk,
            pending=pending,
            chunk_base=chunk_base,
            line_start=line_start,
            last_line_end=last_line_end,
            last_span=last_span,
            start=start,
            max_bytes=max_bytes,
            max_row_bytes=max_row_bytes,
            on_row=on_row,
        )
        if stop:
            break
        chunk_base += len(chunk)
    prefix_digest = prefix_hasher.digest() if prefix_hasher is not None else b""
    return last_line_end, last_span, prefix_digest, prefix_fed


def _count_complete_rows(
    read_line: Callable[[int], bytes], size: int, cancelled: threading.Event | None
) -> tuple[int, int, bytes]:
    position = end = count = 0
    digest = sha256()
    line = bytearray()
    while position < size and (cancelled is None or not cancelled.is_set()):
        data = read_line(min(size - position, _CHUNK_BYTES))
        if not data or (cancelled is not None and cancelled.is_set()):
            break
        position += len(data)
        line.extend(data)
        if data.endswith(b"\n"):
            start = Position(start=0, offset=end, lines=0, sha256="")
            count += sum(raw.row is not None for raw in iter_rows_after(start, line))
            digest.update(line)
            end = position
            line.clear()
    return end, count, digest.digest()


def decoded_rows(start: int, data: bytes) -> tuple[FileRow, ...]:
    return tuple(
        FileRow(raw.start, raw.end, _scrubbed(raw.row))
        for raw in rows_after(Position(start=0, offset=start, lines=0, sha256=""), data)
        if raw.row is not None
    )


def _scrubbed(row: Mapping[str, object] | None) -> Mapping[str, object]:
    if row is None:
        raise ValueError("a bad row has no content")
    _ = scrub(row)
    return row


# meiva:note
# The rows of a record that its parser could not use, said once for each kind (the CLI, the anomaly and its detail)
# by the process that reads records. The record is the CLI's own and moves with its version, so a row of a kind this
# code does not know is skipped, never guessed at; the report is how a kind a newer CLI began to write is noticed
# instead of being silently absent from the timeline. A parser lives for one read and a page is read again on every
# poll, so the memory of what was said is not the parser's: one instance belongs to the process (the ops daemon for
# every timeline it answers, a live sink for its turn) and is given to each parser it builds. What it remembers is
# bounded like the projector's own reports (`REPORTED_LIMIT`, the latest kinds), and a restart says each kind again.
# The ops daemon reads from several worker threads, hence the lock.
# meiva:link base/lm/harness/docs/transcript-projection.md
class UnreadRows:
    def __init__(self) -> None:
        self._reported: RecentSet[tuple[str, str, str]] = RecentSet(REPORTED_LIMIT)
        self._lock = threading.Lock()

    def report(self, cli: str, anomaly: Anomaly) -> None:
        mark = (cli, anomaly.anomaly.value, anomaly.detail)
        with self._lock:
            if mark in self._reported:
                return
            self._reported.add(mark)
        logger.warning(
            "a row of the {cli} record is not read: {kind} {detail}",
            event="harness_record_row_unread",
            cli=cli,
            kind=anomaly.anomaly.value,
            detail=anomaly.detail,
        )
