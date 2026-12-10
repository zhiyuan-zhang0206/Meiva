# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from __future__ import annotations

import json
from collections.abc import Mapping
from hashlib import sha256
from io import BufferedReader
from pathlib import Path

from base.lm.harness.antigravity.timing_store import (
    MAX_SIDECAR_BYTES,
    TimingRecord,
    decode_timings,
    measurement_for_row,
    timing_path,
)
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    ROW_KEY,
    BoundInput,
    DroppedInput,
    InputBindingRef,
    SentInput,
    decode_ledger_entry,
    inputs_path,
    load_ledger,
    record_unproven_inputs,
)
from base.lm.harness.session.transcript.record_file import (
    Block,
    FileRow,
    Position,
    RecordReadBudgetError,
    rows_after,
)
from base.log import logger
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    FileBatch,
    PrefixCheck,
    ReadBudget,
    RecordMove,
    SourceCandidate,
    SourceCut,
    SourceUnprovenError,
    TimingCheck,
    file_snapshot,
    probe,
    read_jsonl,
    read_sealed_rows,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    PreparedSource,
    SourceWatermark,
)


def _digest(values: tuple[object, ...]) -> str:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _ledger_candidate(offset: int, row: Mapping[str, object], _raw: bytes) -> SourceCandidate:
    match decode_ledger_entry(row):
        case SentInput(key, minimum, digest, images):
            return SourceCandidate(
                f"sent:{key}", None, _digest((key, minimum, digest, images)), row, offset
            )
        case BoundInput(key, origin, row_digest):
            proof = (key, origin) if row_digest is None else (key, origin, row_digest)
            return SourceCandidate(f"bound:{key}", origin, _digest(proof), row, offset)
        case DroppedInput(key):
            return SourceCandidate(f"dropped:{key}", None, _digest((key,)), row, offset)
        case None:
            raise SourceUnprovenError(f"unknown complete input ledger entry at {offset}")


def read_input_ledger(
    path: Path,
    cut: SourceCut,
    *,
    end: int | None,
    budget: ReadBudget,
    end_anchor: str | None = None,
    checkpoint: PrefixCheck | None = None,
) -> FileBatch:
    return read_jsonl(
        path,
        cut,
        end=end,
        budget=budget,
        end_anchor=end_anchor,
        checkpoint=checkpoint,
        decode=_ledger_candidate,
    )


def _read_planner_row(
    handle: BufferedReader, offset: int, limit: int
) -> tuple[Mapping[str, object], int] | None:
    if limit <= 0:
        return None
    consumed = 0
    if offset:
        _ = handle.seek(offset - 1)
        if handle.read(1) != b"\n":
            raise SourceUnprovenError("a timing offset is not a planner row boundary")
        consumed = 1
    else:
        _ = handle.seek(0)
    remaining = limit - consumed
    if remaining <= 0:
        return None
    raw = handle.readline(remaining + 1)
    if len(raw) > remaining:
        return None
    rows = rows_after(Position(start=0, offset=offset, lines=0, sha256=""), raw)
    if len(rows) != 1 or rows[0].row is None or rows[0].row.get("type") != "PLANNER_RESPONSE":
        raise SourceUnprovenError("a timing entry has no complete planner row at its offset")
    return rows[0].row, consumed + len(raw)


def _timing_candidates(
    record: BufferedReader,
    timing: TimingRecord,
    budget: ReadBudget,
    *,
    start_index: int = 0,
) -> tuple[tuple[SourceCandidate, ...], int, int]:
    offsets = sorted(map(int, timing.entries))
    total = len(offsets)
    candidates: list[SourceCandidate] = []
    bytes_used = 0
    index = start_index
    while index < total:
        if len(candidates) >= budget.max_rows:
            break
        if candidates and bytes_used >= budget.max_bytes:
            break
        offset = offsets[index]
        if not candidates:
            loaded = _read_planner_row(record, offset, budget.single_row_bytes)
            if loaded is None:
                raise RecordReadBudgetError("a timing planner row exceeds the read budget")
        else:
            loaded = _read_planner_row(record, offset, budget.max_bytes - bytes_used)
            if loaded is None:
                break
        row, consumed = loaded
        value = measurement_for_row(timing, offset, row)
        if value is None:
            raise SourceUnprovenError("a timing entry does not match its planner fingerprint")
        candidates.append(
            SourceCandidate(
                f"timing:{offset}:{value.fingerprint}",
                offset,
                _digest((value.fingerprint, value.ms)),
                {"fingerprint": value.fingerprint, "ms": value.ms},
            )
        )
        bytes_used += consumed
        index += 1
    return tuple(candidates), index, total


def read_timings(
    main_path: Path,
    *,
    budget: ReadBudget,
    cut: SourceCut = ZERO_CUT,
    checkpoint: TimingCheck | None = None,
) -> FileBatch:
    sidecar = timing_path(main_path)
    if probe(sidecar) is None:
        return FileBatch(ZERO_CUT, (), more=False, stamp=None)
    cap = min(budget.sidecar_bytes, MAX_SIDECAR_BYTES)
    max_growth = max(budget.max_prefix_bytes or 0, budget.single_row_bytes)
    try:
        with file_snapshot(sidecar) as (handle, stamp), file_snapshot(main_path) as (record, _):
            raw = handle.read(cap + 1)
            if len(raw) > cap:
                raise RecordReadBudgetError("the timing snapshot exceeds the read budget")
            try:
                timing = decode_timings(
                    main_path, raw, allow_growth=True, max_growth_bytes=max_growth
                )
            except ValueError as exc:
                raise SourceUnprovenError("the timing snapshot does not validate") from exc
            if timing is None:
                raise SourceUnprovenError("the timing snapshot revision does not match its record")
            anchor = sha256(raw).hexdigest()
            start_index = (
                checkpoint.processed
                if checkpoint is not None
                and checkpoint.stamp == stamp
                and checkpoint.anchor_digest == anchor
                and 0 <= checkpoint.processed <= len(timing.entries)
                else 0
            )
            candidates, next_index, total = _timing_candidates(
                record, timing, budget, start_index=start_index
            )
    except FileNotFoundError:
        raise SourceUnprovenError("the timing snapshot or its record disappeared") from None
    more = next_index < total
    progress = TimingCheck(stamp, anchor, next_index, total)
    next_cut = cut if more else SourceCut(stamp[2], total, anchor)
    return FileBatch(next_cut, candidates, more=more, stamp=stamp, timing_check=progress)


def pin_timing_cut(main_path: Path, *, budget: ReadBudget) -> SourceCut:
    checkpoint: TimingCheck | None = None
    expected_stamp = None
    while True:
        batch = read_timings(main_path, budget=budget, checkpoint=checkpoint)
        if batch.stamp is None:
            return ZERO_CUT
        if expected_stamp is None:
            expected_stamp = batch.stamp
        elif batch.stamp != expected_stamp:
            raise SourceUnprovenError("the timing snapshot changed while it was being verified")
        if not batch.more:
            return batch.cut
        next_check = batch.timing_check
        if next_check is None or (
            checkpoint is not None and next_check.processed <= checkpoint.processed
        ):
            raise SourceUnprovenError("timing verification did not advance")
        checkpoint = next_check


def persist_ledger_revocations(prepared: PreparedSource) -> None:
    record = Path(prepared.watermark.locator)
    if prepared.batch.stamp != probe(record):
        raise SourceUnprovenError("the record changed before its input revocations were persisted")
    if record_unproven_inputs(inputs_path(record), prepared.unproven_inputs):
        logger.warning(
            "Antigravity input binding revoked after record repair could not prove its row",
            event="antigravity_input_binding_unproven",
            agent_id=prepared.binding.agent_id,
        )


def agy_timeline_enrichments(
    source: SourceWatermark, batch: FileBatch, budget: ReadBudget
) -> tuple[
    tuple[tuple[int, str], ...],
    tuple[tuple[int, int], ...],
    tuple[FileRow, ...],
    tuple[InputBindingRef, ...],
]:
    path = Path(source.locator)
    record = AntigravityRecordFile(path)
    signature = record.watch_signature()
    rows = _timeline_rows(batch)
    original_offsets = set(rows)
    try:
        relocated, unproven = _moved_ledger_rows(path, source, batch, budget, rows)
        if not rows:
            _require_same_agy_snapshot(record, signature)
            return (), (), (), unproven
        block = record.enrich_sealed_rows(
            Block(
                source.complete_position,
                batch.cut.position,
                tuple(sorted(rows.values(), key=lambda row: row.offset)),
            ),
            relocated=relocated,
        )
    except (OSError, RecordReadBudgetError):
        if batch.repair is not None:
            raise SourceUnprovenError(
                "Antigravity input evidence could not be checked during repair"
            ) from None
        return (), (), (), ()
    _require_same_agy_snapshot(record, signature)
    input_keys, reasoning_ms = _timeline_input_evidence(block)
    relocated_inputs = tuple(
        rows[offset] for offset, _ in input_keys if offset not in original_offsets
    )
    return input_keys, reasoning_ms, relocated_inputs, unproven


def _require_same_agy_snapshot(
    record: AntigravityRecordFile, signature: tuple[int, ...] | None
) -> None:
    if record.watch_signature() != signature:
        raise SourceUnprovenError("Antigravity input evidence changed before sealing")


def _timeline_input_evidence(
    block: Block,
) -> tuple[tuple[tuple[int, str], ...], tuple[tuple[int, int], ...]]:
    input_keys = tuple(
        (row.offset, key)
        for row in block.rows
        if row.offset not in block.unavailable_offsets
        and isinstance(key := row.row.get(ROW_KEY), str)
    )
    reasoning_ms = tuple(
        (row.offset, ms)
        for row in block.rows
        if isinstance(ms := row.row.get("meiva_reasoning_ms"), int) and not isinstance(ms, bool)
    )
    return input_keys, reasoning_ms


def _timeline_rows(batch: FileBatch) -> dict[int, FileRow]:
    return {
        item.main_offset: FileRow(item.main_offset, item.record_end, item.data)
        for item in batch.candidates
        if item.main_offset is not None
        and item.record_end is not None
        and item.data.get("type") in ("USER_INPUT", "PLANNER_RESPONSE")
    }


def _moved_ledger_rows(
    path: Path,
    source: SourceWatermark,
    batch: FileBatch,
    budget: ReadBudget,
    rows: dict[int, FileRow],
) -> tuple[dict[int, int | None], tuple[InputBindingRef, ...]]:
    if batch.repair is None:
        return {}, ()
    ledger = load_ledger(inputs_path(path), max_bytes=MAX_SCAN_BYTES)
    offsets = {item.offset for item in ledger.bound_entries()}
    if not offsets:
        return {}, ()
    affected = _affected_legacy_bindings(
        ledger.bound_entries(), source, batch.repair.anchor.position
    )
    relocated: dict[int, int | None] = dict.fromkeys(offset for _, offset in affected)
    for move in batch.repair.moves:
        if not move.input_row:
            continue
        if move.old_start in offsets:
            relocated[move.old_start] = move.new_start
        if move.new_start + move.length > batch.cut.position:
            continue
        rows[move.new_start] = _read_moved_input(path, move, budget)
    return relocated, tuple(
        ref for ref in affected if relocated[ref[1]] is None and ref not in ledger.unproven
    )


def _read_moved_input(path: Path, move: RecordMove, budget: ReadBudget) -> FileRow:
    end = move.new_start + move.length
    moved, more = read_sealed_rows(path, move.new_start, end, budget)
    if more or len(moved) != 1 or moved[0].content_digest != move.digest:
        raise SourceUnprovenError("a relocated Antigravity input row changed before sealing")
    return FileRow(move.new_start, end, moved[0].data)


def _affected_legacy_bindings(
    bindings: tuple[BoundInput, ...], source: SourceWatermark, first_unproved: int
) -> tuple[InputBindingRef, ...]:
    return tuple(
        (item.key, item.offset)
        for item in bindings
        if item.row_digest is None and first_unproved <= item.offset < source.complete_position
    )
