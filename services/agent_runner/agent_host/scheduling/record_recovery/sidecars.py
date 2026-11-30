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
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    DroppedInput,
    SentInput,
    decode_ledger_entry,
)
from base.lm.harness.session.transcript.record_file import (
    Position,
    RecordReadBudgetError,
    rows_after,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    FileBatch,
    PrefixCheck,
    ReadBudget,
    SourceCandidate,
    SourceCut,
    SourceUnprovenError,
    file_snapshot,
    probe,
    read_jsonl,
)


def _digest(values: tuple[object, ...]) -> str:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _ledger_candidate(offset: int, row: Mapping[str, object], _raw: bytes) -> SourceCandidate:
    match decode_ledger_entry(row):
        case SentInput(key, minimum, digest, images):
            return SourceCandidate(
                f"sent:{key}", None, _digest((key, minimum, digest, images)), row, offset
            )
        case BoundInput(key, origin):
            return SourceCandidate(f"bound:{key}", origin, _digest((key, origin)), row, offset)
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


def _planner_row(
    handle: BufferedReader, offset: int, remaining: int
) -> tuple[Mapping[str, object], int]:
    if remaining <= 0:
        raise RecordReadBudgetError("timing planner validation exceeds the read budget")
    if offset:
        _ = handle.seek(offset - 1)
        if handle.read(1) != b"\n":
            raise SourceUnprovenError("a timing offset is not a planner row boundary")
        remaining -= 1
    else:
        _ = handle.seek(0)
    raw = handle.readline(remaining + 1)
    if len(raw) > remaining:
        raise RecordReadBudgetError("a timing planner row exceeds the read budget")
    rows = rows_after(Position(start=0, offset=offset, lines=0, sha256=""), raw)
    if len(rows) != 1 or rows[0].row is None or rows[0].row.get("type") != "PLANNER_RESPONSE":
        raise SourceUnprovenError("a timing entry has no complete planner row at its offset")
    return rows[0].row, remaining - len(raw)


def _timing_candidates(
    record: BufferedReader, timing: TimingRecord, budget: ReadBudget
) -> tuple[SourceCandidate, ...]:
    if len(timing.entries) > budget.max_rows:
        raise RecordReadBudgetError("the timing snapshot exceeds the entity budget")
    candidates: list[SourceCandidate] = []
    remaining = budget.max_prefix_bytes
    for offset in sorted(map(int, timing.entries)):
        row, remaining = _planner_row(record, offset, remaining)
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
    return tuple(candidates)


def read_timings(main_path: Path, *, budget: ReadBudget) -> FileBatch:
    sidecar = timing_path(main_path)
    if probe(sidecar) is None:
        return FileBatch(ZERO_CUT, (), more=False, stamp=None)
    cap = min(budget.max_bytes, MAX_SIDECAR_BYTES)
    try:
        with file_snapshot(sidecar) as (handle, stamp), file_snapshot(main_path) as (record, _):
            raw = handle.read(cap + 1)
            if len(raw) > cap:
                raise RecordReadBudgetError("the timing snapshot exceeds the read budget")
            try:
                timing = decode_timings(
                    main_path, raw, allow_growth=True, max_growth_bytes=budget.max_prefix_bytes
                )
            except ValueError as exc:
                raise SourceUnprovenError("the timing snapshot does not validate") from exc
            if timing is None:
                raise SourceUnprovenError("the timing snapshot revision does not match its record")
            candidates = _timing_candidates(record, timing, budget)
            anchor = sha256(raw).hexdigest()
    except FileNotFoundError:
        raise SourceUnprovenError("the timing snapshot or its record disappeared") from None
    cut = SourceCut(stamp[2], len(candidates), anchor)
    return FileBatch(cut, candidates, more=False, stamp=stamp)
