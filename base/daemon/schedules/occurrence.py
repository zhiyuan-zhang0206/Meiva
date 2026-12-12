from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

__all__ = [
    "ClaimDecision",
    "ClaimRejectionReason",
    "ClaimStoreResult",
    "CustodyGate",
    "OccurrenceKey",
    "OccurrenceRecord",
    "OccurrenceState",
    "OccurrenceStorePort",
    "OccurrenceTransition",
    "ScheduleCustodyPort",
    "TransitionDecision",
    "TransitionRejectionReason",
    "TransitionStoreResult",
    "apply_occurrence_transition",
    "canonical_nominal_fire_at",
    "evaluate_claim",
    "evaluate_transition",
    "mark_completed",
    "mark_execution_unknown",
]


class OccurrenceState(StrEnum):
    CLAIMED = "claimed"
    EXECUTION_UNKNOWN = "execution_unknown"
    COMPLETED = "completed"


class OccurrenceTransition(StrEnum):
    MARK_EXECUTION_UNKNOWN = "mark_execution_unknown"
    MARK_COMPLETED = "mark_completed"


class ClaimRejectionReason(StrEnum):
    NOT_OWNER = "not_owner"
    FROZEN = "frozen"
    ALREADY_CLAIMED = "already_claimed"
    EXECUTION_UNKNOWN = "execution_unknown"
    ALREADY_COMPLETED = "already_completed"


class TransitionRejectionReason(StrEnum):
    NOT_OWNER = "not_owner"
    FROZEN = "frozen"
    GENERATION_MISMATCH = "generation_mismatch"
    ALREADY_COMPLETED = "already_completed"
    ALREADY_IN_TARGET_STATE = "already_in_target_state"


def canonical_nominal_fire_at(nominal_fire_at: datetime) -> datetime:
    if nominal_fire_at.tzinfo is None or nominal_fire_at.utcoffset() is None:
        raise ValueError("nominal_fire_at must be timezone-aware")
    return nominal_fire_at.astimezone(UTC)


def _validate_schedule_id(schedule_id: str) -> str:
    if not schedule_id or schedule_id.strip() != schedule_id or "\x00" in schedule_id:
        raise ValueError("schedule_id must be a non-empty string without outer whitespace or NUL")
    return schedule_id


def _validate_generation(owner_generation: int) -> int:
    if type(owner_generation) is not int:
        raise TypeError("owner_generation must be an int")
    if owner_generation < 0:
        raise ValueError("owner_generation must be non-negative")
    return owner_generation


@dataclass(frozen=True)
class OccurrenceKey:
    schedule_id: str
    nominal_fire_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "schedule_id", _validate_schedule_id(self.schedule_id))
        object.__setattr__(self, "nominal_fire_at", canonical_nominal_fire_at(self.nominal_fire_at))

    @property
    def nominal_fire_at_iso(self) -> str:
        return self.nominal_fire_at.isoformat(timespec="microseconds").replace("+00:00", "Z")

    def as_tuple(self) -> tuple[str, str]:
        return (self.schedule_id, self.nominal_fire_at_iso)

    @classmethod
    def from_iso(cls, schedule_id: str, nominal_fire_at: str) -> OccurrenceKey:
        if not nominal_fire_at.strip():
            raise ValueError("nominal_fire_at ISO string must be non-empty")
        parsed = datetime.fromisoformat(nominal_fire_at)
        return cls(schedule_id=schedule_id, nominal_fire_at=parsed)


@dataclass(frozen=True)
class OccurrenceRecord:
    key: OccurrenceKey
    state: OccurrenceState
    owner_generation: int

    def __post_init__(self) -> None:
        if not isinstance(self.state, OccurrenceState):
            object.__setattr__(self, "state", OccurrenceState(self.state))
        object.__setattr__(self, "owner_generation", _validate_generation(self.owner_generation))


@dataclass(frozen=True)
class CustodyGate:
    is_owner: bool
    frozen: bool
    owner_generation: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_generation", _validate_generation(self.owner_generation))


@dataclass(frozen=True)
class ClaimDecision:
    admitted: bool
    reason: ClaimRejectionReason | None
    next_record: OccurrenceRecord | None


@dataclass(frozen=True)
class TransitionDecision:
    admitted: bool
    reason: TransitionRejectionReason | None
    next_record: OccurrenceRecord | None


@dataclass(frozen=True)
class ClaimStoreResult:
    decision: ClaimDecision
    record: OccurrenceRecord | None
    inserted: bool


@dataclass(frozen=True)
class TransitionStoreResult:
    decision: TransitionDecision
    record: OccurrenceRecord | None
    transitioned: bool


def _rejected(reason: ClaimRejectionReason) -> ClaimDecision:
    return ClaimDecision(admitted=False, reason=reason, next_record=None)


def _rejected_transition(reason: TransitionRejectionReason) -> TransitionDecision:
    return TransitionDecision(admitted=False, reason=reason, next_record=None)


def evaluate_claim(
    key: OccurrenceKey,
    existing: OccurrenceRecord | None,
    custody: CustodyGate,
) -> ClaimDecision:
    if existing is not None:
        if existing.key != key:
            raise ValueError("existing occurrence key does not match requested key")
        if existing.state is OccurrenceState.CLAIMED:
            return _rejected(ClaimRejectionReason.ALREADY_CLAIMED)
        if existing.state is OccurrenceState.EXECUTION_UNKNOWN:
            return _rejected(ClaimRejectionReason.EXECUTION_UNKNOWN)
        if existing.state is OccurrenceState.COMPLETED:
            return _rejected(ClaimRejectionReason.ALREADY_COMPLETED)
        raise ValueError(f"unsupported occurrence state: {existing.state!r}")

    if not custody.is_owner:
        return _rejected(ClaimRejectionReason.NOT_OWNER)
    if custody.frozen:
        return _rejected(ClaimRejectionReason.FROZEN)

    return ClaimDecision(
        admitted=True,
        reason=None,
        next_record=OccurrenceRecord(
            key=key,
            state=OccurrenceState.CLAIMED,
            owner_generation=custody.owner_generation,
        ),
    )


def mark_execution_unknown(record: OccurrenceRecord) -> OccurrenceRecord:
    if record.state is OccurrenceState.COMPLETED:
        raise ValueError("completed occurrence cannot transition to execution_unknown")
    if record.state is OccurrenceState.EXECUTION_UNKNOWN:
        return record
    return OccurrenceRecord(
        key=record.key,
        state=OccurrenceState.EXECUTION_UNKNOWN,
        owner_generation=record.owner_generation,
    )


def mark_completed(record: OccurrenceRecord) -> OccurrenceRecord:
    if record.state is OccurrenceState.COMPLETED:
        return record
    return OccurrenceRecord(
        key=record.key,
        state=OccurrenceState.COMPLETED,
        owner_generation=record.owner_generation,
    )


def apply_occurrence_transition(
    current: OccurrenceRecord,
    transition: OccurrenceTransition,
) -> OccurrenceRecord:
    if current.state is OccurrenceState.COMPLETED:
        raise ValueError("completed occurrence is terminal and cannot transition")
    if transition is OccurrenceTransition.MARK_EXECUTION_UNKNOWN:
        return mark_execution_unknown(current)
    return mark_completed(current)


def evaluate_transition(
    current: OccurrenceRecord,
    transition: OccurrenceTransition,
    custody: CustodyGate,
    *,
    expected_generation: int,
) -> TransitionDecision:
    if not custody.is_owner:
        return _rejected_transition(TransitionRejectionReason.NOT_OWNER)
    if custody.frozen:
        return _rejected_transition(TransitionRejectionReason.FROZEN)
    if current.owner_generation != _validate_generation(expected_generation) or (
        custody.owner_generation != current.owner_generation
    ):
        return _rejected_transition(TransitionRejectionReason.GENERATION_MISMATCH)
    if current.state is OccurrenceState.COMPLETED:
        return _rejected_transition(TransitionRejectionReason.ALREADY_COMPLETED)
    next_record = apply_occurrence_transition(current, transition)
    if next_record == current:
        return _rejected_transition(TransitionRejectionReason.ALREADY_IN_TARGET_STATE)
    return TransitionDecision(admitted=True, reason=None, next_record=next_record)


class ScheduleCustodyPort(Protocol):
    def read_custody(self, schedule_id: str) -> CustodyGate: ...


class OccurrenceStorePort(Protocol):
    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None: ...

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult: ...

    def transition_occurrence(
        self,
        key: OccurrenceKey,
        transition: OccurrenceTransition,
        *,
        expected_generation: int,
    ) -> TransitionStoreResult: ...
