from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from base.lm.harness.antigravity.transcript.input_store import Ledger, answers, row_input_key
from base.lm.harness.session.evidence.model import (
    HeuristicInputMatch,
    Indeterminate,
    InputAttempt,
    ReconciledInput,
)
from base.lm.harness.session.evidence.record import RecordRow, read_record

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class AgySegmentReceipt:
    attempt: InputAttempt
    input_offset: int
    sealed_end: int
    segment_sha256: str
    transport_proof_ref: str


def inspect_antigravity(
    path: Path | None,
    attempt: InputAttempt,
    *,
    max_bytes: int,
    ledger: Ledger | None = None,
    receipt: AgySegmentReceipt | None = None,
) -> ReconciledInput:
    record = read_record(path, max_bytes=max_bytes)
    if isinstance(record, Indeterminate):
        return ReconciledInput(attempt, "unknown", record)
    if receipt is not None:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    match = _heuristic(record.rows, ledger or Ledger(), attempt.input_key)
    return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"), match)


def _heuristic(rows: Sequence[RecordRow], ledger: Ledger, key: str) -> HeuristicInputMatch | None:
    originals = tuple(sent for sent in ledger.sent if sent.key == key)
    for row in rows:
        if row.fields.get("type") != "USER_INPUT":
            continue
        hinted = ledger.bound.get(row.offset) == key or row_input_key(row.fields, [key]) == key
        if not hinted and not any(
            row.offset >= sent.min_offset and answers(row.fields, sent) for sent in originals
        ):
            continue
        candidates = {
            sent.key
            for sent in ledger.sent
            if row.offset >= sent.min_offset and answers(row.fields, sent)
        }
        bound = ledger.bound.get(row.offset)
        if bound:
            candidates.add(bound)
        candidates.add(key)
        return HeuristicInputMatch(tuple(sorted(candidates)), f"agy:{row.offset}")
    return None
