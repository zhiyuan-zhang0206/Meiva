from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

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
    OccurrenceLaunchOutcome,
    admit_and_run_occurrence,
    settle_occurrence,
)


class _MutableCustody:
    def __init__(self, gate: CustodyGate) -> None:
        self.gate = gate

    def read_custody(self, schedule_id: str) -> CustodyGate:
        return self.gate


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
    ) -> TransitionStoreResult:
        slot = key.as_tuple()
        current = self._records.get(slot)
        if current is None:
            raise ValueError("cannot transition missing occurrence")
        live_custody = self._custody.read_custody(key.schedule_id)
        decision = evaluate_transition(current, transition, live_custody)
        if not decision.admitted or decision.next_record is None:
            return TransitionStoreResult(decision=decision, record=current, transitioned=False)
        self._records[slot] = decision.next_record
        return TransitionStoreResult(
            decision=decision, record=decision.next_record, transitioned=True
        )


def test_admit_and_run_claims_launches_completes_and_blocks_duplicate() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    store = _InMemoryOccurrenceStore(custody)
    launches: list[OccurrenceKey] = []

    def _launch(k: OccurrenceKey) -> bool:
        launches.append(k)
        return True

    k_utc = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    k_sh = OccurrenceKey("sched-1", datetime(2026, 12, 12, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai")))

    first = admit_and_run_occurrence(store, k_utc, _launch)
    assert first.launched is True
    assert first.outcome is OccurrenceLaunchOutcome.COMPLETED
    assert first.transition is not None and first.transition.transitioned is True
    assert store.read_occurrence(k_utc) == OccurrenceRecord(
        key=k_utc, state=OccurrenceState.COMPLETED, owner_generation=1
    )

    dup = admit_and_run_occurrence(store, k_sh, _launch)
    assert dup.launched is False
    assert dup.outcome is OccurrenceLaunchOutcome.NOT_ADMITTED
    assert dup.claim.decision.reason is ClaimRejectionReason.ALREADY_COMPLETED
    assert launches == [k_utc]


def test_unknown_outcome_marks_execution_unknown_and_never_redispatches() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=2))
    store = _InMemoryOccurrenceStore(custody)
    launches = 0

    def _crash(_key: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        raise RuntimeError("runner crashed mid-launch")

    key = OccurrenceKey("sched-crash", datetime(2026, 12, 12, 1, 0, tzinfo=UTC))
    first = admit_and_run_occurrence(store, key, _crash)
    assert first.launched is True
    assert first.outcome is OccurrenceLaunchOutcome.UNKNOWN
    assert isinstance(first.error, RuntimeError)
    assert first.transition is not None and first.transition.transitioned is True
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=2
    )

    retry = admit_and_run_occurrence(store, key, _crash)
    assert retry.launched is False
    assert retry.outcome is OccurrenceLaunchOutcome.NOT_ADMITTED
    assert retry.claim.decision.reason is ClaimRejectionReason.EXECUTION_UNKNOWN
    assert launches == 1

    settled = settle_occurrence(store, key, known_completed=True)
    assert settled.transitioned is True
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.COMPLETED, owner_generation=2
    )


def test_freeze_before_and_during_launch_blocks_claim_and_settlement() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=True, owner_generation=3))
    store = _InMemoryOccurrenceStore(custody)
    launches = 0

    k_blocked = OccurrenceKey("sched-freeze", datetime(2026, 12, 12, 2, 0, tzinfo=UTC))
    blocked = admit_and_run_occurrence(store, k_blocked, lambda _k: True)
    assert blocked.launched is False
    assert blocked.claim.decision.reason is ClaimRejectionReason.FROZEN

    custody.gate = CustodyGate(is_owner=True, frozen=False, owner_generation=3)
    k_race = OccurrenceKey("sched-freeze", datetime(2026, 12, 12, 3, 0, tzinfo=UTC))

    def _freeze_mid_launch(_k: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        custody.gate = CustodyGate(is_owner=True, frozen=True, owner_generation=3)
        return True

    raced = admit_and_run_occurrence(store, k_race, _freeze_mid_launch)
    assert raced.launched is True
    assert raced.transition is not None
    assert raced.transition.transitioned is False
    assert raced.transition.decision.reason is TransitionRejectionReason.FROZEN
    assert store.read_occurrence(k_race) == OccurrenceRecord(
        key=k_race, state=OccurrenceState.CLAIMED, owner_generation=3
    )
    assert launches == 1


def test_handoff_during_launch_rejects_old_owner_settlement() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=7))
    store = _InMemoryOccurrenceStore(custody)
    key = OccurrenceKey("sched-handoff", datetime(2026, 12, 12, 4, 0, tzinfo=UTC))

    def _handoff_mid_launch(_k: OccurrenceKey) -> bool:
        custody.gate = CustodyGate(is_owner=False, frozen=False, owner_generation=8)
        return True

    res = admit_and_run_occurrence(store, key, _handoff_mid_launch)
    assert res.launched is True
    assert res.transition is not None
    assert res.transition.transitioned is False
    assert res.transition.decision.reason is TransitionRejectionReason.NOT_OWNER
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=7
    )


def test_freeze_after_claim_before_launch_aborts_without_invoking_launcher() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=5))
    key = OccurrenceKey("sched-prelaunch-freeze", datetime(2026, 12, 12, 5, 0, tzinfo=UTC))
    launches = 0

    class _FreezeAfterClaimStore(_InMemoryOccurrenceStore):
        def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
            res = super().claim_occurrence(key)
            custody.gate = CustodyGate(is_owner=True, frozen=True, owner_generation=5)
            return res

    raced_store = _FreezeAfterClaimStore(custody)

    def _launch(_k: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        return True

    res = admit_and_run_occurrence(raced_store, key, _launch, pre_launch_custody=custody)
    assert res.launched is False
    assert res.outcome is OccurrenceLaunchOutcome.ABORTED_BEFORE_LAUNCH
    assert res.pre_launch_rejection is TransitionRejectionReason.FROZEN
    assert res.claim.inserted is True
    assert res.transition is None
    assert launches == 0
    assert raced_store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=5
    )


def test_handoff_after_claim_before_launch_aborts_without_invoking_launcher() -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=5))
    key = OccurrenceKey("sched-prelaunch-handoff", datetime(2026, 12, 12, 6, 0, tzinfo=UTC))
    launches = 0

    class _HandoffAfterClaimStore(_InMemoryOccurrenceStore):
        def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
            res = super().claim_occurrence(key)
            custody.gate = CustodyGate(is_owner=False, frozen=False, owner_generation=6)
            return res

    raced_store = _HandoffAfterClaimStore(custody)

    def _launch(_k: OccurrenceKey) -> bool:
        nonlocal launches
        launches += 1
        return True

    res = admit_and_run_occurrence(raced_store, key, _launch, pre_launch_custody=custody)
    assert res.launched is False
    assert res.outcome is OccurrenceLaunchOutcome.ABORTED_BEFORE_LAUNCH
    assert res.pre_launch_rejection is TransitionRejectionReason.NOT_OWNER
    assert res.claim.inserted is True
    assert res.transition is None
    assert launches == 0
    assert raced_store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=5
    )
