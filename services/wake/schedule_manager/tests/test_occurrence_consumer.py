from __future__ import annotations

import inspect
import threading
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from base.daemon.schedules.occurrence import (
    ClaimRejectionReason,
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceTransition,
    ScheduleCustodyPort,
    TransitionRejectionReason,
    TransitionStoreResult,
    evaluate_claim,
    evaluate_transition,
)
from services.wake.schedule_manager.occurrence_consumer import (
    LaunchAdmission,
    OccurrenceLaunchOutcome,
    admit_and_run_occurrence,
    settle_occurrence,
)


class _MutableCustody:
    def __init__(self, gate: CustodyGate) -> None:
        self.gate = gate

    def read_custody(self, schedule_id: str) -> CustodyGate:
        return self.gate


class _SerializedLaunchGate:
    def __init__(self, custody: _MutableCustody) -> None:
        self._custody = custody
        self._cond = threading.Condition()
        self._in_flight = 0

    def acquire_launch(
        self,
        occurrence: OccurrenceKey,
        claimed_generation: int,
    ) -> LaunchAdmission:
        with self._cond:
            gate = self._custody.read_custody(occurrence.schedule_id)
            if not gate.is_owner:
                return LaunchAdmission(
                    admitted=False, reason=TransitionRejectionReason.NOT_OWNER, lease=None
                )
            if gate.frozen:
                return LaunchAdmission(
                    admitted=False, reason=TransitionRejectionReason.FROZEN, lease=None
                )
            if gate.owner_generation != claimed_generation:
                return LaunchAdmission(
                    admitted=False,
                    reason=TransitionRejectionReason.GENERATION_MISMATCH,
                    lease=None,
                )
            self._in_flight += 1
            return LaunchAdmission(admitted=True, reason=None, lease=_GateLease(self))

    def release(self) -> None:
        with self._cond:
            self._in_flight -= 1
            self._cond.notify_all()

    def freeze_and_drain(self, *, next_gate: CustodyGate) -> None:
        with self._cond:
            self._custody.gate = next_gate
            while self._in_flight > 0:
                _ = self._cond.wait(timeout=2.0)


class _GateLease:
    def __init__(self, gate: _SerializedLaunchGate) -> None:
        self._gate = gate
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._gate.release()


class _InMemoryOccurrenceStore:
    def __init__(self, custody: ScheduleCustodyPort) -> None:
        self._custody = custody
        self._records: dict[tuple[str, str], OccurrenceRecord] = {}

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        return self._records.get(key.as_tuple())

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        slot = key.as_tuple()
        existing = self._records.get(slot)
        live_custody = self._custody.read_custody(key.schedule_id)
        decision = evaluate_claim(key, existing, live_custody)
        if not decision.admitted or decision.next_record is None:
            return ClaimStoreResult(decision=decision, record=existing, inserted=False)
        self._records[slot] = decision.next_record
        return ClaimStoreResult(decision=decision, record=decision.next_record, inserted=True)

    def transition_occurrence(
        self,
        key: OccurrenceKey,
        transition: OccurrenceTransition,
        *,
        expected_generation: int,
    ) -> TransitionStoreResult:
        slot = key.as_tuple()
        current = self._records.get(slot)
        if current is None:
            raise ValueError("cannot transition missing occurrence")
        live_custody = self._custody.read_custody(key.schedule_id)
        decision = evaluate_transition(
            current,
            transition,
            live_custody,
            expected_generation=expected_generation,
        )
        if not decision.admitted or decision.next_record is None:
            return TransitionStoreResult(decision=decision, record=current, transitioned=False)
        self._records[slot] = decision.next_record
        return TransitionStoreResult(
            decision=decision, record=decision.next_record, transitioned=True
        )


def test_admit_and_run_claims_launches_completes_and_blocks_duplicate() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    gate = _SerializedLaunchGate(custody)
    store = _InMemoryOccurrenceStore(custody)
    launches: list[OccurrenceKey] = []

    def _launch(k: OccurrenceKey) -> bool:
        launches.append(k)
        return True

    k_utc = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    k_sh = OccurrenceKey("sched-1", datetime(2026, 12, 12, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai")))

    first = admit_and_run_occurrence(store, k_utc, _launch, launch_admission=gate)
    assert first.launched is True
    assert first.launcher_completed is True
    assert first.settled is True
    assert first.outcome is OccurrenceLaunchOutcome.SETTLED_COMPLETED
    assert store.read_occurrence(k_utc) == OccurrenceRecord(
        key=k_utc, state=OccurrenceState.COMPLETED, owner_generation=1
    )

    dup = admit_and_run_occurrence(store, k_sh, _launch, launch_admission=gate)
    assert dup.launched is False
    assert dup.launcher_completed is None
    assert dup.settled is False
    assert dup.outcome is OccurrenceLaunchOutcome.NOT_ADMITTED
    assert dup.claim.decision.reason is ClaimRejectionReason.ALREADY_COMPLETED
    assert launches == [k_utc]


def test_unknown_outcome_marks_execution_unknown_and_never_redispatches() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=2))
    gate = _SerializedLaunchGate(custody)
    store = _InMemoryOccurrenceStore(custody)
    launches = 0

    def _crash(_key: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        raise RuntimeError("runner crashed mid-launch")

    key = OccurrenceKey("sched-crash", datetime(2026, 12, 12, 1, 0, tzinfo=UTC))
    first = admit_and_run_occurrence(store, key, _crash, launch_admission=gate)
    assert first.launched is True
    assert first.launcher_completed is None
    assert first.settled is True
    assert first.outcome is OccurrenceLaunchOutcome.SETTLED_UNKNOWN
    assert isinstance(first.error, RuntimeError)
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=2
    )

    retry = admit_and_run_occurrence(store, key, _crash, launch_admission=gate)
    assert retry.launched is False
    assert retry.outcome is OccurrenceLaunchOutcome.NOT_ADMITTED
    assert retry.claim.decision.reason is ClaimRejectionReason.EXECUTION_UNKNOWN
    assert launches == 1

    settled = settle_occurrence(store, key, expected_generation=2, known_completed=True)
    assert settled.transitioned is True
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.COMPLETED, owner_generation=2
    )


def test_freeze_wins_serialized_launch_gate_after_claim_with_zero_launch() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=5))
    gate = _SerializedLaunchGate(custody)
    key = OccurrenceKey("sched-prelaunch-freeze", datetime(2026, 12, 12, 5, 0, tzinfo=UTC))
    launches = 0

    class _FreezeAfterClaimStore(_InMemoryOccurrenceStore):
        def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
            res = super().claim_occurrence(key)
            gate.freeze_and_drain(
                next_gate=CustodyGate(is_owner=True, frozen=True, owner_generation=5)
            )
            return res

    raced_store = _FreezeAfterClaimStore(custody)

    def _launch(_k: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        return True

    res = admit_and_run_occurrence(raced_store, key, _launch, launch_admission=gate)
    assert res.launched is False
    assert res.launcher_completed is None
    assert res.settled is False
    assert res.outcome is OccurrenceLaunchOutcome.ABORTED_BEFORE_LAUNCH
    assert res.pre_launch_rejection is TransitionRejectionReason.FROZEN
    assert res.claim.inserted is True
    assert res.transition is None
    assert launches == 0
    assert raced_store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=5
    )


def test_launch_wins_gate_drain_waits_and_post_launch_rejection_is_not_completed() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=7))
    gate = _SerializedLaunchGate(custody)
    store = _InMemoryOccurrenceStore(custody)
    key = OccurrenceKey("sched-drain", datetime(2026, 12, 12, 6, 0, tzinfo=UTC))

    launcher_entered = threading.Event()
    allow_launcher_exit = threading.Event()
    drain_finished = threading.Event()

    def _drain_worker() -> None:
        assert launcher_entered.wait(timeout=2.0)
        gate.freeze_and_drain(
            next_gate=CustodyGate(is_owner=False, frozen=False, owner_generation=8)
        )
        drain_finished.set()

    def _launch(_k: OccurrenceKey) -> bool:
        launcher_entered.set()
        assert not drain_finished.wait(timeout=0.05)
        allow_launcher_exit.set()
        return True

    drain_thread = threading.Thread(target=_drain_worker, daemon=True)
    drain_thread.start()

    res = admit_and_run_occurrence(store, key, _launch, launch_admission=gate)
    drain_thread.join(timeout=2.0)

    assert allow_launcher_exit.is_set()
    assert drain_finished.is_set()
    assert res.launched is True
    assert res.launcher_completed is True
    assert res.settled is False
    assert res.outcome is OccurrenceLaunchOutcome.SETTLEMENT_REJECTED
    assert res.transition is not None
    assert res.transition.decision.reason is TransitionRejectionReason.NOT_OWNER
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=7
    )


def test_launch_admission_is_required_and_must_carry_lease_when_admitted() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    store = _InMemoryOccurrenceStore(custody)
    key = OccurrenceKey("sched-req", datetime(2026, 12, 12, 7, 0, tzinfo=UTC))

    def _noop(_k: OccurrenceKey) -> bool:
        return True

    with pytest.raises(TypeError, match="launch_admission"):
        _ = inspect.signature(admit_and_run_occurrence).bind(store, key, _noop)

    with pytest.raises(ValueError, match="non-None LaunchLease"):
        _ = LaunchAdmission(admitted=True, reason=None, lease=None)

    with pytest.raises(ValueError, match="rejection reason"):
        _ = LaunchAdmission(admitted=False, reason=None, lease=None)
