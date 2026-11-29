from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.transcript.input_store import Ledger, answers, row_input_key
from base.lm.harness.session.evidence.model import (
    HeuristicInputMatch,
    Indeterminate,
    InputAttempt,
    ReconciledInput,
    SegmentProof,
    VerifiedInputBinding,
    in_segment,
)
from base.lm.harness.session.evidence.record import RecordRow, RecordSnapshot, read_record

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
        return _verified_segment(record, attempt, receipt)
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


def _verified_segment(
    record: RecordSnapshot, attempt: InputAttempt, receipt: AgySegmentReceipt
) -> ReconciledInput:
    if receipt.attempt != attempt or not receipt.transport_proof_ref:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    start, end = receipt.input_offset, receipt.sealed_end
    if not 0 <= start < end <= len(record.data):
        return ReconciledInput(attempt, "unknown", Indeterminate("unsealed"))
    rows = tuple(row for row in record.rows if start <= row.offset < end)
    if not rows or rows[0].offset != start or rows[-1].end != end:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    if hashlib.sha256(record.data[start:end]).hexdigest() != receipt.segment_sha256:
        return ReconciledInput(attempt, "unknown", Indeterminate("source_changed"))
    anchor = rows[0].fields
    if anchor.get("type") != "USER_INPUT" or anchor.get("status") != "DONE":
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    output = _planner_output(rows[1:])
    if isinstance(output, Indeterminate):
        return ReconciledInput(attempt, "unknown", output)
    binding = VerifiedInputBinding(
        "unique_causal_binding", attempt.input_key, receipt.transport_proof_ref
    )
    proof = SegmentProof(attempt.binding, f"agy:{start}:{end}", f"agy:{start}", binding)
    return in_segment(attempt, proof, output, f"agy:{end}:{receipt.segment_sha256}")


def _planner_output(rows: Sequence[RecordRow]) -> str | Indeterminate | None:
    first_output = None
    for row in rows:
        fields = row.fields
        kind, status = fields.get("type"), fields.get("status")
        if kind in ("CHECKPOINT", "ERROR_MESSAGE", "GENERIC") and status in (
            "DONE",
            "ERROR",
            "INVALID",
        ):
            continue
        if kind != "PLANNER_RESPONSE":
            return Indeterminate("ambiguous")
        if status != "DONE":
            return Indeterminate("unsealed")
        key = _planner_key(row.offset, fields)
        if isinstance(key, Indeterminate):
            return key
        first_output = first_output or key
    return first_output


def _planner_key(offset: int, fields: Mapping[str, object]) -> str | Indeterminate | None:
    text, calls = fields.get("content", ""), fields.get("tool_calls", [])
    if not isinstance(text, str) or not is_object_list(calls):
        return Indeterminate("ambiguous")
    if any(
        not is_object_dict(call)
        or not isinstance(call.get("name"), str)
        or not is_object_dict(call.get("args"))
        for call in calls
    ):
        return Indeterminate("ambiguous")
    if text.strip():
        return f"agy:{offset}"
    return f"agy:{offset}:call:0" if calls else None
