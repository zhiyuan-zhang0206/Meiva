from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceStorePort,
    OccurrenceTransition,
    ScheduleCustodyPort,
    TransitionRejectionReason,
    TransitionStoreResult,
)

__all__ = [
    "OccurrenceDispatchResult",
    "OccurrenceLaunchOutcome",
    "admit_and_run_occurrence",
    "settle_occurrence",
]

_log = logging.getLogger(__name__)


class OccurrenceLaunchOutcome(StrEnum):
    NOT_ADMITTED = "not_admitted"
    ABORTED_BEFORE_LAUNCH = "aborted_before_launch"
    COMPLETED = "completed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OccurrenceDispatchResult:
    launched: bool
    outcome: OccurrenceLaunchOutcome
    claim: ClaimStoreResult
    transition: TransitionStoreResult | None
    pre_launch_rejection: TransitionRejectionReason | None = None
    error: Exception | None = None


def _pre_launch_rejection(
    gate: CustodyGate,
    claimed_generation: int,
) -> TransitionRejectionReason | None:
    if not gate.is_owner:
        return TransitionRejectionReason.NOT_OWNER
    if gate.frozen:
        return TransitionRejectionReason.FROZEN
    if gate.owner_generation != claimed_generation:
        return TransitionRejectionReason.GENERATION_MISMATCH
    return None


def _run_launcher_and_settle(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    claim_res: ClaimStoreResult,
    launcher: Callable[[OccurrenceKey], bool],
) -> OccurrenceDispatchResult:
    try:
        completed = launcher(key)
    except Exception as exc:
        trans_res = store.transition_occurrence(key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN)
        _log.warning(
            "occurrence %s@%s launcher raised %s; transition=%s reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            type(exc).__name__,
            trans_res.transitioned,
            trans_res.decision.reason,
        )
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
    if not trans_res.transitioned:
        _log.warning(
            "occurrence %s@%s post-launch transition %s rejected: reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            target_transition.value,
            trans_res.decision.reason,
        )
    return OccurrenceDispatchResult(
        launched=True,
        outcome=outcome,
        claim=claim_res,
        transition=trans_res,
    )


def admit_and_run_occurrence(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    launcher: Callable[[OccurrenceKey], bool],
    *,
    pre_launch_custody: ScheduleCustodyPort | None = None,
) -> OccurrenceDispatchResult:
    claim_res = store.claim_occurrence(key)
    if not claim_res.inserted:
        _log.info(
            "occurrence %s@%s not admitted: reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            claim_res.decision.reason,
        )
        return OccurrenceDispatchResult(
            launched=False,
            outcome=OccurrenceLaunchOutcome.NOT_ADMITTED,
            claim=claim_res,
            transition=None,
        )

    if pre_launch_custody is not None and claim_res.record is not None:
        gate = pre_launch_custody.read_custody(key.schedule_id)
        rejection = _pre_launch_rejection(gate, claim_res.record.owner_generation)
        if rejection is not None:
            _log.warning(
                "occurrence %s@%s aborted after claim before launch: reason=%s",
                key.schedule_id,
                key.nominal_fire_at_iso,
                rejection,
            )
            return OccurrenceDispatchResult(
                launched=False,
                outcome=OccurrenceLaunchOutcome.ABORTED_BEFORE_LAUNCH,
                claim=claim_res,
                transition=None,
                pre_launch_rejection=rejection,
            )

    return _run_launcher_and_settle(store, key, claim_res, launcher)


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
