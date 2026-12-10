from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import override

from base.lm.harness.antigravity.timing_store import (
    TimingRecord,
    load_timings,
    measurement_for_row,
    timing_path,
)
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    ROW_KEY,
    InputBindingLocation,
    Ledger,
    SentInput,
    answers,
    input_ledger_signature,
    inputs_path,
    load_ledger,
    matching_pending_inputs,
    resolve_unbound,
    unbound_inputs,
    verified_bound_inputs,
)
from base.lm.harness.antigravity.transcript.text import legacy_marker_digest
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    Block,
    FileRow,
    QuoteRow,
    RecordFile,
    RecordPrefix,
    RecordReadBudgetError,
)

# meiva:link base/lm/harness/docs/transcript-projection.md
_QUOTE_LEDGER_BYTES = BLOCK_BYTES
_QUOTE_MATCH_CHECKS = 4096


class AntigravityRecordFile(RecordFile):
    def __init__(
        self,
        path: Path,
        scan_bytes: int = MAX_SCAN_BYTES,
        *,
        committed_inputs: Sequence[InputBindingLocation] = (),
        input_binding_authorized: bool = True,
    ) -> None:
        super().__init__(path)
        self._committed_inputs = committed_inputs
        self._input_binding_authorized = input_binding_authorized
        self._scan_bytes = scan_bytes
        self._record = path
        self._timings = timing_path(path)
        self._inputs = inputs_path(path)
        self._ledger_data: Ledger | None = None
        self._ledger_signature: tuple[int, ...] | None = None
        self._scan: dict[int, str] = {}
        self._scan_signature: tuple[int, ...] | None = None
        self._loaded = False
        self._signature: tuple[int, ...] | None = None
        self._data: TimingRecord | None = None

    def revision(self) -> int:
        data = self._load()
        if data is None or self._signature is None:
            return 0
        timing_mtime_ns, timing_ino, timing_size = self._signature[:3]
        return hash((timing_mtime_ns, timing_ino, timing_size, len(data.entries))) or 1

    def watch_signature(self) -> tuple[int, ...] | None:
        base = super().watch_signature()
        if base is None:
            return None
        try:
            timing = self._timings.stat()
        except OSError:
            timing_part = (0, 0, 0)
        else:
            timing_part = (timing.st_ino, timing.st_size, timing.st_mtime_ns)
        return (*base, *timing_part, *input_ledger_signature(self._inputs))

    def _ledger(self) -> Ledger:
        signature = input_ledger_signature(self._inputs)
        if signature != self._ledger_signature or self._ledger_data is None:
            self._ledger_data, self._ledger_signature = self._load_input_ledger(), signature
        return self._ledger_data

    def _load_input_ledger(
        self, max_bytes: int | None = None, *, staged: Sequence[InputBindingLocation] = ()
    ) -> Ledger:
        if not self._input_binding_authorized:
            return Ledger()
        ledger = load_ledger(self._inputs, max_bytes=max_bytes)
        if not self._committed_inputs and not staged:
            return ledger
        locations = {
            item.ref: item for item in (*ledger.locations, *self._committed_inputs, *staged)
        }
        return replace(ledger, locations=tuple(locations.values()))

    def _bindings(self, block: Block, ledger: Ledger) -> Mapping[int, str]:
        blocked: set[int] = set()
        bound = self._verified_bindings(block, ledger, blocked)
        unbound = unbound_inputs(ledger)
        takes = (
            file.offset not in bound
            and file.offset not in blocked
            and any(file.offset >= sent.min_offset and answers(file.row, sent) for sent in unbound)
            for file in block.rows
        )
        if any(takes):
            for offset, key in self._scanned(ledger, unbound).items():
                if offset not in blocked:
                    _ = bound.setdefault(offset, key)
        return bound

    def _verified_bindings(
        self,
        block: Block,
        ledger: Ledger,
        blocked: set[int],
    ) -> dict[int, str]:
        inputs = [file for file in block.rows if file.row.get("type") == "USER_INPUT"]
        if not inputs or not ledger.bound:
            return {}
        rows, minimum = self._binding_window(block, ledger, inputs)
        verified = verified_bound_inputs(rows, ledger, blocked=blocked, minimum_covered=minimum)
        return {file.offset: verified[file.offset] for file in inputs if file.offset in verified}

    def _binding_window(
        self, block: Block, ledger: Ledger, inputs: Sequence[FileRow]
    ) -> tuple[list[tuple[int, Mapping[str, object]]], int]:
        rows = [(file.offset, file.row) for file in block.rows]
        if not self._could_match_legacy(ledger, inputs):
            return rows, block.start
        complete = self.complete_record_end()
        if block.end >= complete:
            return rows, block.start
        floor = max(0, block.start - self._scan_bytes // 2)
        raw = RecordFile(self._record).rows_forward(floor, self._scan_bytes)
        if raw.end < complete or raw.end < block.end:
            return rows, complete + 1
        observed = {file.offset: file.row for file in raw.rows if file.offset > floor or not floor}
        if any(observed.get(file.offset) != file.row for file in inputs):
            return rows, complete + 1
        return list(observed.items()), floor

    @staticmethod
    def _could_match_legacy(ledger: Ledger, inputs: Sequence[FileRow]) -> bool:
        proved = {item.ref for item in ledger.locations}
        legacy = {
            item.key
            for item in ledger.bound_entries()
            if item.row_digest is None and (item.key, item.offset) not in proved
        }
        return any(
            sent.key in legacy and any(answers(file.row, sent) for file in inputs)
            for sent in ledger.sent
        )

    def _scanned(self, ledger: Ledger, unbound: Sequence[SentInput]) -> dict[int, str]:
        signature = self.watch_signature()
        if signature is None or signature != self._scan_signature:
            floor = self.size() - self._scan_bytes
            near = [sent for sent in unbound if sent.min_offset >= floor]
            rows = (
                RecordFile(self._record).rows_after(min(s.min_offset for s in near)).rows
                if near
                else ()
            )
            found = [(row.offset, row.row) for row in rows]
            blocked: set[int] = set()
            claimed = verified_bound_inputs(found, ledger, blocked=blocked)
            matched = resolve_unbound(found, claimed, near, blocked=blocked)
            self._scan = {offset: key for offset, key in matched.items() if offset not in claimed}
            self._scan_signature = signature
        return self._scan

    def _load(self) -> TimingRecord | None:
        try:
            timing, raw = self._timings.stat(), self._record.stat()
            signature = (
                timing.st_mtime_ns,
                timing.st_ino,
                timing.st_size,
                raw.st_mtime_ns,
                raw.st_ino,
                raw.st_size,
            )
        except OSError:
            signature = None
        if not self._loaded or signature != self._signature:
            self._signature = signature
            self._data = load_timings(self._record, allow_growth=True)
            self._loaded = True
        return self._data

    @contextmanager
    def quote_row(self, offset: int, *, inbound: bool) -> Generator[QuoteRow | None]:
        self.prepare_reading(offset)
        row = super().row_at(offset)
        if row is None:
            yield None
            return
        key = self._quote_input_key(row) if inbound else None
        fields = self._with_input_key(row.row, key)
        row = FileRow(row.offset, row.end, fields)
        yield QuoteRow(row, lambda: row.end == self.complete_record_end())

    def _quote_input_key(self, file: FileRow) -> str | None:
        content = file.row.get("content")
        if file.row.get("type") != "USER_INPUT" or not isinstance(content, str):
            return None
        ledger = self._load_input_ledger(_QUOTE_LEDGER_BYTES)
        blocked: set[int] = set()
        bound = self._verified_bindings(Block(file.offset, file.end, (file,)), ledger, blocked)
        if file.offset in bound or file.offset in blocked:
            return bound.get(file.offset)
        if legacy_marker_digest(content) is not None:
            return None
        unbound = unbound_inputs(ledger)
        candidates = matching_pending_inputs(file, unbound)
        if not candidates:
            return None
        return self._quote_reconcile(file, ledger, unbound, candidates)

    def _with_input_key(self, row: Mapping[str, object], key: str | None) -> dict[str, object]:
        fields = dict(row)
        _ = fields.pop(ROW_KEY, None)
        if row.get("type") == "USER_INPUT" and (
            key is not None or not self._input_binding_authorized
        ):
            fields[ROW_KEY] = key
        return fields

    def _quote_reconcile(
        self,
        file: FileRow,
        ledger: Ledger,
        unbound: Sequence[SentInput],
        candidates: Sequence[SentInput],
    ) -> str | None:
        scan_bytes = min(self._scan_bytes, MAX_SCAN_BYTES)
        floor = self.size() - scan_bytes
        if any(sent.min_offset < floor for sent in candidates):
            raise RecordReadBudgetError(
                "The relevant input predates the quote reconciliation window"
            )
        near = [sent for sent in unbound if sent.min_offset >= floor]
        start = min(sent.min_offset for sent in near)
        raw = RecordFile(self._record).rows_forward(start, min(scan_bytes, file.end - start))
        if raw.end < file.end:
            raise RecordReadBudgetError("The target row exceeds the quote reconciliation window")
        rows = [(row.offset, row.row) for row in raw.rows]
        blocked: set[int] = set()
        claimed = verified_bound_inputs(rows, ledger, blocked=blocked)
        if file.offset in claimed:
            return None
        return resolve_unbound(
            rows, claimed, near, max_checks=_QUOTE_MATCH_CHECKS, blocked=blocked
        ).get(file.offset)

    @override
    def enrich_sealed_rows(
        self, block: Block, *, locations: Sequence[InputBindingLocation] = ()
    ) -> Block:
        inputs = frozenset(
            file.offset for file in block.rows if file.row.get("type") == "USER_INPUT"
        )
        if not inputs:
            return self._enrich(block, bound={})
        try:
            ledger = self._load_input_ledger(MAX_SCAN_BYTES, staged=locations)
        except (ValueError, RecursionError):
            return self._enrich(replace(block, unavailable_offsets=inputs), bound={})
        rows = [(file.offset, file.row) for file in block.rows if file.offset in inputs]
        pending = [sent for sent in unbound_inputs(ledger) if sent.min_offset >= block.start]
        blocked: set[int] = set()
        bound = self._verified_bindings(block, ledger, blocked)
        return self._enrich(block, bound=resolve_unbound(rows, bound, pending, blocked=blocked))

    def row_at(self, offset: int) -> FileRow | None:
        row = super().row_at(offset)
        return self._enrich(Block(row.offset, row.end, (row,))).rows[0] if row else None

    def rows_before(self, end: int, want: int = BLOCK_BYTES) -> Block:
        return self._enrich(super().rows_before(end, want))

    def rows_after(self, start: int, *, prefix: RecordPrefix | None = None) -> Block:
        return self._enrich(super().rows_after(start, prefix=prefix))

    def rows_forward(self, start: int, want: int = BLOCK_BYTES) -> Block:
        return self._enrich(super().rows_forward(start, want))

    def _enrich(self, block: Block, *, bound: Mapping[int, str] | None = None) -> Block:
        if bound is None:
            data = self._load()
            bound = self._bindings(block, self._ledger()) if self._input_binding_authorized else {}
        else:
            data = load_timings(self._record)
        rows: list[FileRow] = []
        for file in block.rows:
            row = file.row
            value = None if data is None else measurement_for_row(data, file.offset, row)
            ms = value.ms if value is not None else None
            enriched = self._with_input_key(row, bound.get(file.offset))
            enriched["meiva_reasoning_ms"] = ms
            rows.append(FileRow(file.offset, file.end, enriched))
        return replace(block, rows=tuple(rows))
