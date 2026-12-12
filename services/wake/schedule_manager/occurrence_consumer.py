from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    OccurrenceKey,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionStoreResult,
)

__all__ = [
    "OccurrenceDispatchResult",
    "OccurrenceLaunchOutcome",
    "admit_and_run_occurrence",
    "settle_occurrence",
]


class OccurrenceLaunchOutcome(StrEnum):
    NOT_ADMITTED = "not_admitted"
    COMPLETED = "completed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OccurrenceDispatchResult:
    launched: bool
    outcome: OccurrenceLaunchOutcome
    claim: ClaimStoreResult
    transition: TransitionStoreResult | None
    error: Exception | None = None


def admit_and_run_occurrence(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    launcher: Callable[[OccurrenceKey], bool],
) -> OccurrenceDispatchResult:
    claim_res = store.claim_occurrence(key)
    if not claim_res.inserted:
        return OccurrenceDispatchResult(
            launched=False,
            outcome=OccurrenceLaunchOutcome.NOT_ADMITTED,
            claim=claim_res,
            transition=None,
        )

    try:
        completed = launcher(key)
    except Exception as exc:
        trans_res = store.transition_occurrence(key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN)
        return OccurrenceDispatchResult(
            launched=True,
            outcome=OccurrenceLaunchOutcome.UNKNOWN,
            claim=claim_res,
            transition=trans_res,
            error=exc,
        )

    if not isinstance(completed, bool):
        raise TypeError("occurrence launcher must return bool")

    target_transition = (
        OccurrenceTransition.MARK_COMPLETED
        if completed
        else OccurrenceTransition.MARK_EXECUTION_UNKNOWN
    )
    outcome = OccurrenceLaunchOutcome.COMPLETED if completed else OccurrenceLaunchOutcome.UNKNOWN
    trans_res = store.transition_occurrence(key, target_transition)
    return OccurrenceDispatchResult(
        launched=True,
        outcome=outcome,
        claim=claim_res,
        transition=trans_res,
    )


def settle_occurrence(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    *,
    known_completed: bool,
) -> TransitionStoreResult:
    transition = (
        OccurrenceTransition.MARK_COMPLETED
        if known_completed
        else OccurrenceTransition.MARK_EXECUTION_UNKNOWN
    )
    return store.transition_occurrence(key, transition)
