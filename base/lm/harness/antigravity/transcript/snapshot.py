from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.acp import Evidence, planner_block_key
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    ROW_KEY,
    FreshInputBindings,
    Ledger,
    bind_inputs,
    fresh_input_bindings,
    input_ledger_signature,
    input_row_digest,
    inputs_path,
    load_ledger,
    record_bound_inputs,
    resolve_inputs,
    row_input_key,
    unbound_inputs,
    verified_bound_inputs,
)
from base.lm.harness.events import ProviderRecordProjection
from base.lm.harness.session.transcript.entries import Compaction
from base.lm.harness.session.transcript.record_file import FileRow, RecordFile, RecordPrefix

from .parse import ParseState, parse_row

PrefixReader = Callable[[str, Path | None, Event], RecordPrefix | None]


def projected_block_key(offsets: Sequence[int], evidence: Evidence | None) -> str | None:
    if evidence is None:
        return None
    row, field, ordinal = evidence
    return planner_block_key(offsets[row], field, ordinal)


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
    fresh: FreshInputBindings | None = None
    file_id: tuple[int, int] | None = None
    matches_prefix: bool = False

    def latest_compaction(self) -> tuple[tuple[int, int] | None, int] | None:
        for row, offset in zip(reversed(self.rows), reversed(self.offsets), strict=True):
            if row.get("type") == "CHECKPOINT":
                _, entries = parse_row(ParseState(), row, offset=offset)
                if any(isinstance(entry, Compaction) for entry in entries):
                    return self.file_id, offset
        return None

    def persist_bindings(self) -> None:
        if self.fresh is not None:
            record_bound_inputs(*self.fresh)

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


def _format_row(record: FileRow, key: str | None) -> dict[str, object]:
    if key is not None:
        return {**record.row, ROW_KEY: key}
    return {k: v for k, v in record.row.items() if k != ROW_KEY}


class IncrementalTranscriptReader:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._file_id: tuple[int, int] | None = None
        self._read_end = 0
        self._watch_sig: tuple[int, ...] | None = None
        self._inputs_sig: tuple[int, ...] | None = None
        self._file_rows: list[FileRow] = []
        self._rows: list[dict[str, object]] = []
        self._offsets: tuple[int, ...] = ()
        self._offset_index: dict[int, int] = {}
        self._applied_keys: dict[int, str] = {}
        self._has_unbound = False
        self._pending_fresh: FreshInputBindings | None = None

    def reset(self) -> None:
        with self._lock:
            self._clear()

    def _clear(self) -> None:
        self._path = None
        self._file_id = None
        self._read_end = 0
        self._watch_sig = None
        self._inputs_sig = None
        self._file_rows = []
        self._rows = []
        self._offsets = ()
        self._offset_index = {}
        self._applied_keys = {}
        self._has_unbound = False
        self._pending_fresh = None

    def for_session(
        self,
        session_id: str | None,
        *,
        home: Path | None,
        prefix: RecordPrefix | None = None,
    ) -> TranscriptSnapshot:
        return self.read(
            transcript_path(session_id, home=home) if session_id else None, prefix=prefix
        )

    def read(self, path: Path | None, *, prefix: RecordPrefix | None = None) -> TranscriptSnapshot:
        with self._lock:
            if path is None:
                self._clear()
                return TranscriptSnapshot([], ())
            if prefix is not None:
                return TranscriptSnapshot.read(path, prefix=prefix)
            watch_sig = RecordFile(path).watch_signature()
            if watch_sig is None:
                self._clear()
                return TranscriptSnapshot([], ())
            file_id = (watch_sig[0], watch_sig[1])
            file_size = watch_sig[2]
            ledger_path = inputs_path(path)
            inputs_sig = input_ledger_signature(ledger_path)

            if (
                path == self._path
                and watch_sig == self._watch_sig
                and inputs_sig == self._inputs_sig
            ):
                return TranscriptSnapshot(
                    list(self._rows),
                    self._offsets,
                    self._pending_fresh,
                    self._file_id,
                    matches_prefix=False,
                )

            if path == self._path and file_id == self._file_id and file_size >= self._read_end:
                return self._read_incremental(path, watch_sig, ledger_path, inputs_sig)

            return self._read_full(path, watch_sig, ledger_path, inputs_sig)

    def _read_full(
        self,
        path: Path,
        watch_sig: tuple[int, ...],
        ledger_path: Path,
        inputs_sig: tuple[int, ...],
    ) -> TranscriptSnapshot:
        try:
            block = RecordFile(path).rows_after(0)
        except OSError:
            self._clear()
            return TranscriptSnapshot([], ())
        ledger = load_ledger(ledger_path)
        rows, fresh = bind_inputs(path, block.rows)
        self._path = path
        self._file_id = block.file_id
        self._read_end = block.end
        self._watch_sig = watch_sig
        self._inputs_sig = inputs_sig
        self._file_rows = list(block.rows)
        self._rows = rows
        self._offsets = tuple(record.offset for record in block.rows)
        self._offset_index = {offset: idx for idx, offset in enumerate(self._offsets)}
        self._applied_keys = {
            record.offset: key
            for record, row in zip(block.rows, rows, strict=True)
            if isinstance(key := row.get(ROW_KEY), str)
        }
        self._has_unbound = bool(unbound_inputs(ledger))
        self._pending_fresh = fresh
        return TranscriptSnapshot(
            list(self._rows), self._offsets, fresh, self._file_id, matches_prefix=False
        )

    def _read_incremental(
        self,
        path: Path,
        watch_sig: tuple[int, ...],
        ledger_path: Path,
        inputs_sig: tuple[int, ...],
    ) -> TranscriptSnapshot:
        new_records = self._append_tail(path, watch_sig)
        if new_records is None:
            return self._read_full(path, watch_sig, ledger_path, inputs_sig)
        self._watch_sig = watch_sig
        if inputs_sig == self._inputs_sig and not self._has_unbound:
            self._rows.extend(
                _format_row(record, self._applied_keys.get(record.offset)) for record in new_records
            )
            self._pending_fresh = None
            return self._snapshot(None)
        ledger = load_ledger(ledger_path)
        self._inputs_sig = inputs_sig
        self._has_unbound = bool(unbound_inputs(ledger))
        self._rows.extend(_format_row(record, None) for record in new_records)
        resolved, fresh = self._resolve_bindings(ledger_path, ledger)
        self._apply_bindings(resolved)
        self._pending_fresh = fresh
        return self._snapshot(fresh)

    def _snapshot(self, fresh: FreshInputBindings | None) -> TranscriptSnapshot:
        return TranscriptSnapshot(
            list(self._rows), self._offsets, fresh, self._file_id, matches_prefix=False
        )

    def _append_tail(self, path: Path, watch_sig: tuple[int, ...]) -> tuple[FileRow, ...] | None:
        if watch_sig == self._watch_sig:
            return ()
        try:
            record = RecordFile(path)
            if self._file_rows and record.row_at(self._file_rows[-1].offset) != self._file_rows[-1]:
                return None
            block = record.rows_after(self._read_end)
        except OSError:
            self._clear()
            return ()
        if block.file_id != self._file_id:
            return None
        self._read_end = block.end
        if not block.rows:
            return ()
        base_idx = len(self._file_rows)
        self._file_rows.extend(block.rows)
        new_offsets = tuple(record.offset for record in block.rows)
        self._offsets = (*self._offsets, *new_offsets)
        for rel_idx, offset in enumerate(new_offsets):
            self._offset_index[offset] = base_idx + rel_idx
        return block.rows

    def _resolve_bindings(
        self, ledger_path: Path, ledger: Ledger
    ) -> tuple[dict[int, str], FreshInputBindings | None]:
        blocked: set[int] = set()
        resolved = verified_bound_inputs(
            [(record.offset, record.row) for record in self._file_rows], ledger, blocked=blocked
        )
        if self._has_unbound and self._file_rows:
            floor = self._file_rows[-1].offset - MAX_SCAN_BYTES
            scan_rows = [
                (record.offset, record.row) for record in self._file_rows if record.offset >= floor
            ]
            for offset, key in resolve_inputs(scan_rows, ledger).items():
                if offset not in blocked:
                    _ = resolved.setdefault(offset, key)
        return resolved, fresh_input_bindings(ledger_path, self._file_rows, resolved, ledger)

    def _apply_bindings(self, resolved: Mapping[int, str]) -> None:
        for offset in set(self._applied_keys) | set(resolved):
            idx = self._offset_index.get(offset)
            if idx is None:
                continue
            new_key = resolved.get(offset)
            if self._applied_keys.get(offset) == new_key:
                continue
            self._rows[idx] = _format_row(self._file_rows[idx], new_key)
            if new_key is None:
                _ = self._applied_keys.pop(offset, None)
            else:
                self._applied_keys[offset] = new_key


def make_record_projection(
    transcript: TranscriptSnapshot,
    keys: Sequence[str],
    base: int,
    span: Sequence[tuple[str | None, int, int]],
) -> ProviderRecordProjection | None:
    if transcript.file_id is None:
        return None
    anchors: dict[str, int] = {}
    for index in range(base, base + span[-1][2] + 1):
        key = row_input_key(transcript.rows[index], keys)
        if key is not None:
            if key in anchors:
                return None
            anchors[key] = index
    if tuple(anchors) != tuple(keys) or any(
        anchors.get(key or "") != base + input_index for key, input_index, _ in span
    ):
        return None
    key = keys[0]
    return ProviderRecordProjection(
        transcript.file_id,
        key,
        _projection_row(transcript, anchors[key]),
        tuple(_projection_row(transcript, base + index) for _, _, index in span),
        tuple(
            (steered, *_projection_row(transcript, index))
            for steered, index in tuple(anchors.items())[1:]
        ),
    )


def _projection_row(transcript: TranscriptSnapshot, index: int) -> tuple[int, str]:
    return transcript.offsets[index], input_row_digest(transcript.rows[index])
