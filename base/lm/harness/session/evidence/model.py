from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class RecordBinding:
    binding_id: str
    session: str
    process_generation: int


@dataclass(frozen=True, slots=True)
class InputAttempt:
    binding: RecordBinding
    attempt_id: str
    input_key: str


@dataclass(frozen=True, slots=True)
class VerifiedInputBinding:
    basis: Literal["provider_key", "unique_causal_binding"]
    key: str
    proof_ref: str


@dataclass(frozen=True, slots=True)
class HeuristicInputMatch:
    candidates: tuple[str, ...]
    evidence_ref: str


type InputAttribution = VerifiedInputBinding | HeuristicInputMatch


@dataclass(frozen=True, slots=True)
class SegmentProof:
    binding: RecordBinding
    segment_id: str
    input_anchor: str
    attribution: VerifiedInputBinding


@dataclass(frozen=True, slots=True)
class ConfirmedOutput:
    segment: SegmentProof
    output_key: str


@dataclass(frozen=True, slots=True)
class AbsentInSealedSegment:
    segment: SegmentProof
    closed_cut_ref: str


@dataclass(frozen=True, slots=True)
class Indeterminate:
    reason: Literal["unreadable", "over_budget", "unsealed", "ambiguous", "source_changed"]


type OutputEvidence = ConfirmedOutput | AbsentInSealedSegment | Indeterminate


@dataclass(frozen=True, slots=True)
class PersistedUndelivered:
    attempt: InputAttempt
    queue_receipt: VerifiedInputBinding


@dataclass(frozen=True, slots=True)
class ReconciledInput:
    attempt: InputAttempt
    delivery: Literal["in_context", "persisted_undelivered", "definitely_not_delivered", "unknown"]
    output: OutputEvidence
    attribution: InputAttribution | None = None
    adoption: PersistedUndelivered | None = None


def in_segment(
    attempt: InputAttempt, segment: SegmentProof, output_key: str | None, seal: str
) -> ReconciledInput:
    evidence = (
        AbsentInSealedSegment(segment, seal)
        if output_key is None
        else ConfirmedOutput(segment, output_key)
    )
    return ReconciledInput(attempt, "in_context", evidence, segment.attribution)
