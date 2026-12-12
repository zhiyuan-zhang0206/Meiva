from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    OccurrenceKey,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionRejectionReason,
    TransitionStoreResult,
)

__all__ = [
    "LaunchAdmission",
    "LaunchAdmissionPort",
    "LaunchLease",
    "OccurrenceDispatchResult",
    "OccurrenceLaunchOutcome",
    "admit_and_run_occurrence",
    "settle_occurrence",
]

_log = logging.getLogger(__name__)


class OccurrenceLaunchOutcome(StrEnum):
    NOT_ADMITTED = "not_admitted"
    ABORTED_BEFORE_LAUNCH = "aborted_before_launch"
    SETTLED_COMPLETED = "settled_completed"
    SETTLED_UNKNOWN = "settled_unknown"
    SETTLEMENT_REJECTED = "settlement_rejected"


class LaunchLease(Protocol):
    def release(self) -> None: ...


@dataclass(frozen=True)
class LaunchAdmission:
    admitted: bool
    reason: TransitionRejectionReason | None
    lease: LaunchLease | None

    def __post_init__(self) -> None:
        if self.admitted and self.lease is None:
            raise ValueError("admitted launch must carry a non-None LaunchLease")
        if not self.admitted and self.lease is not None:
            raise ValueError("rejected launch must not carry a LaunchLease")
        if not self.admitted and self.reason is None:
            raise ValueError("rejected launch must specify a rejection reason")


class LaunchAdmissionPort(Protocol):
    def acquire_launch(
        self,
        occurrence: OccurrenceKey,
        claimed_generation: int,
    ) -> LaunchAdmission: ...


@dataclass(frozen=True)
class OccurrenceDispatchResult:
    launched: bool
    launcher_completed: bool | None
    settled: bool
    outcome: OccurrenceLaunchOutcome
    claim: ClaimStoreResult
    transition: TransitionStoreResult | None
    pre_launch_rejection: TransitionRejectionReason | None = None
    error: Exception | None = None


def _invoke_launcher(
    launcher: Callable[[OccurrenceKey], bool],
    key: OccurrenceKey,
) -> bool:
    completed = launcher(key)
    if not isinstance(completed, bool):
        raise TypeError("occurrence launcher must return bool")
    return completed


def _run_launcher_and_settle(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    claim_res: ClaimStoreResult,
    claimed_generation: int,
    launcher: Callable[[OccurrenceKey], bool],
    lease: LaunchLease,
) -> OccurrenceDispatchResult:
    launcher_completed: bool | None = None
    caught_error: Exception | None = None
    try:
        launcher_completed = _invoke_launcher(launcher, key)
    except Exception as exc:
        caught_error = exc
    finally:
        lease.release()

    if caught_error is not None or launcher_completed is None:
        trans_res = store.transition_occurrence(
            key,
            OccurrenceTransition.MARK_EXECUTION_UNKNOWN,
            expected_generation=claimed_generation,
        )
        outcome = (
            OccurrenceLaunchOutcome.SETTLED_UNKNOWN
            if trans_res.transitioned
            else OccurrenceLaunchOutcome.SETTLEMENT_REJECTED
        )
        _log.warning(
            "occurrence %s@%s launcher raised %s; settled=%s reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            type(caught_error).__name__ if caught_error is not None else "Unknown",
            trans_res.transitioned,
            trans_res.decision.reason,
        )
        return OccurrenceDispatchResult(
            launched=True,
            launcher_completed=None,
            settled=trans_res.transitioned,
            outcome=outcome,
            claim=claim_res,
            transition=trans_res,
            error=caught_error,
        )

    target_transition = (
        OccurrenceTransition.MARK_COMPLETED
        if launcher_completed
        else OccurrenceTransition.MARK_EXECUTION_UNKNOWN
    )
    trans_res = store.transition_occurrence(
        key,
        target_transition,
        expected_generation=claimed_generation,
    )
    if not trans_res.transitioned:
        _log.warning(
            "occurrence %s@%s post-launch transition %s rejected: reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            target_transition.value,
            trans_res.decision.reason,
        )
        outcome = OccurrenceLaunchOutcome.SETTLEMENT_REJECTED
    elif launcher_completed:
        outcome = OccurrenceLaunchOutcome.SETTLED_COMPLETED
    else:
        outcome = OccurrenceLaunchOutcome.SETTLED_UNKNOWN

    return OccurrenceDispatchResult(
        launched=True,
        launcher_completed=launcher_completed,
        settled=trans_res.transitioned,
        outcome=outcome,
        claim=claim_res,
        transition=trans_res,
    )


def admit_and_run_occurrence(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    launcher: Callable[[OccurrenceKey], bool],
    *,
    launch_admission: LaunchAdmissionPort,
) -> OccurrenceDispatchResult:
    claim_res = store.claim_occurrence(key)
    if not claim_res.inserted or claim_res.record is None:
        _log.info(
            "occurrence %s@%s not admitted: reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            claim_res.decision.reason,
        )
        return OccurrenceDispatchResult(
            launched=False,
            launcher_completed=None,
            settled=False,
            outcome=OccurrenceLaunchOutcome.NOT_ADMITTED,
            claim=claim_res,
            transition=None,
        )

    claimed_gen = claim_res.record.owner_generation
    admission = launch_admission.acquire_launch(key, claimed_gen)
    if not admission.admitted or admission.lease is None:
        _log.warning(
            "occurrence %s@%s aborted after claim before launch: reason=%s",
            key.schedule_id,
            key.nominal_fire_at_iso,
            admission.reason,
        )
        return OccurrenceDispatchResult(
            launched=False,
            launcher_completed=None,
            settled=False,
            outcome=OccurrenceLaunchOutcome.ABORTED_BEFORE_LAUNCH,
            claim=claim_res,
            transition=None,
            pre_launch_rejection=admission.reason,
        )

    return _run_launcher_and_settle(store, key, claim_res, claimed_gen, launcher, admission.lease)


def settle_occurrence(
    store: OccurrenceStorePort,
    key: OccurrenceKey,
    *,
    expected_generation: int,
    known_completed: bool,
) -> TransitionStoreResult:
    transition = (
        OccurrenceTransition.MARK_COMPLETED
        if known_completed
        else OccurrenceTransition.MARK_EXECUTION_UNKNOWN
    )
    return store.transition_occurrence(key, transition, expected_generation=expected_generation)
