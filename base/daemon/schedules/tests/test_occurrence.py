from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from base.daemon.schedules.occurrence import (
    ClaimRejectionReason,
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceStorePort,
    OccurrenceTransition,
    ScheduleCustodyPort,
    TransitionStoreResult,
    apply_occurrence_transition,
    canonical_nominal_fire_at,
    evaluate_claim,
    mark_completed,
    mark_execution_unknown,
)


class _InMemoryOccurrenceStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str], OccurrenceRecord] = {}

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        return self._records.get(key.as_tuple())

    def claim_occurrence(
        self,
        key: OccurrenceKey,
        *,
        custody_port: ScheduleCustodyPort,
    ) -> ClaimStoreResult:
        slot = key.as_tuple()
        existing = self._records.get(slot)
        live_custody = custody_port.read_custody(key.schedule_id)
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
        owner_generation: int,
    ) -> TransitionStoreResult:
        slot = key.as_tuple()
        current = self._records.get(slot)
        if current is None:
            raise ValueError("cannot transition missing occurrence")
        if (
            current.owner_generation != owner_generation
            or current.state is OccurrenceState.COMPLETED
        ):
            return TransitionStoreResult(record=current, transitioned=False)
        next_record = apply_occurrence_transition(current, transition)
        if next_record == current:
            return TransitionStoreResult(record=current, transitioned=False)
        self._records[slot] = next_record
        return TransitionStoreResult(record=next_record, transitioned=True)


class _MutableCustody:
    def __init__(self, gate: CustodyGate) -> None:
        self.gate = gate

    def read_custody(self, schedule_id: str) -> CustodyGate:
        return self.gate


def test_canonical_key_normalizes_timezones_to_same_utc_identity() -> None:
    shanghai = ZoneInfo("Asia/Shanghai")
    utc_dt = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)
    shanghai_dt = utc_dt.astimezone(shanghai)
    offset_dt = datetime(2026, 12, 11, 19, 0, 0, tzinfo=timezone(timedelta(hours=-5)))

    k_utc = OccurrenceKey("sched-1", utc_dt)
    k_sh = OccurrenceKey("sched-1", shanghai_dt)
    k_off = OccurrenceKey("sched-1", offset_dt)
    k_iso = OccurrenceKey.from_iso("sched-1", "2026-12-12T08:00:00+08:00")

    assert k_utc == k_sh == k_off == k_iso
    assert len({k_utc, k_sh, k_off, k_iso}) == 1
    assert k_utc.nominal_fire_at_iso == "2026-12-12T00:00:00.000000Z"
    assert k_sh.as_tuple() == ("sched-1", "2026-12-12T00:00:00.000000Z")


def test_dst_fold_produces_distinct_canonical_utc_keys() -> None:
    ny = ZoneInfo("America/New_York")
    first_pass = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)
    second_pass = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1)

    k0 = OccurrenceKey("sched-dst", first_pass)
    k1 = OccurrenceKey("sched-dst", second_pass)

    assert k0 != k1
    assert k0.nominal_fire_at_iso == "2026-11-01T05:30:00.000000Z"
    assert k1.nominal_fire_at_iso == "2026-11-01T06:30:00.000000Z"


@pytest.mark.parametrize(
    "bad_dt",
    [
        datetime.fromisoformat("2026-12-12T08:00:00"),
    ],
)
def test_canonical_key_rejects_naive_datetime(bad_dt: datetime) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = canonical_nominal_fire_at(bad_dt)
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = OccurrenceKey("sched-1", bad_dt)
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = OccurrenceKey.from_iso("sched-1", "2026-12-12T08:00:00")


@pytest.mark.parametrize("bad_id", ["", " ", " sched-1", "sched-1 ", "a\x00b"])
def test_canonical_key_rejects_invalid_schedule_id(bad_id: str) -> None:
    with pytest.raises(ValueError, match="schedule_id"):
        _ = OccurrenceKey(bad_id, datetime(2026, 12, 12, 0, 0, tzinfo=UTC))


def test_boundary_rejects_invalid_generation_and_state() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        _ = CustodyGate(is_owner=True, frozen=False, owner_generation=-1)
    with pytest.raises(TypeError, match="int"):
        _ = CustodyGate(is_owner=True, frozen=False, owner_generation=True)
    with pytest.raises(ValueError):
        _ = OccurrenceState("bogus")


def test_evaluate_claim_admits_only_fresh_unfrozen_owner() -> None:
    key = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    decision = evaluate_claim(
        key, None, CustodyGate(is_owner=True, frozen=False, owner_generation=3)
    )
    assert decision.admitted is True
    assert decision.reason is None
    assert decision.next_record == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=3
    )


def test_evaluate_claim_rejects_duplicate_and_unknown_without_redispatch() -> None:
    key = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    custody = CustodyGate(is_owner=True, frozen=False, owner_generation=3)

    claimed = OccurrenceRecord(key=key, state=OccurrenceState.CLAIMED, owner_generation=3)
    d_claimed = evaluate_claim(key, claimed, custody)
    assert d_claimed.admitted is False
    assert d_claimed.reason is ClaimRejectionReason.ALREADY_CLAIMED
    assert d_claimed.next_record is None

    unknown = mark_execution_unknown(claimed)
    d_unknown = evaluate_claim(key, unknown, custody)
    assert d_unknown.admitted is False
    assert d_unknown.reason is ClaimRejectionReason.EXECUTION_UNKNOWN
    assert d_unknown.next_record is None

    completed = mark_completed(unknown)
    d_completed = evaluate_claim(key, completed, custody)
    assert d_completed.admitted is False
    assert d_completed.reason is ClaimRejectionReason.ALREADY_COMPLETED
    assert d_completed.next_record is None


def test_evaluate_claim_enforces_freeze_and_ownership_gates() -> None:
    key = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))

    d_frozen = evaluate_claim(
        key, None, CustodyGate(is_owner=True, frozen=True, owner_generation=3)
    )
    assert d_frozen.admitted is False
    assert d_frozen.reason is ClaimRejectionReason.FROZEN
    assert d_frozen.next_record is None

    d_non_owner = evaluate_claim(
        key, None, CustodyGate(is_owner=False, frozen=False, owner_generation=3)
    )
    assert d_non_owner.admitted is False
    assert d_non_owner.reason is ClaimRejectionReason.NOT_OWNER
    assert d_non_owner.next_record is None


def test_evaluate_claim_rejects_mismatched_existing_key() -> None:
    key1 = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    key2 = OccurrenceKey("sched-1", datetime(2026, 12, 12, 1, 0, tzinfo=UTC))
    existing = OccurrenceRecord(key=key2, state=OccurrenceState.CLAIMED, owner_generation=1)
    with pytest.raises(ValueError, match="does not match"):
        _ = evaluate_claim(
            key1, existing, CustodyGate(is_owner=True, frozen=False, owner_generation=1)
        )


def test_completed_occurrence_is_always_terminal() -> None:
    key = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    completed = OccurrenceRecord(key=key, state=OccurrenceState.COMPLETED, owner_generation=1)
    with pytest.raises(ValueError, match="completed"):
        _ = mark_execution_unknown(completed)
    with pytest.raises(ValueError, match="terminal"):
        _ = apply_occurrence_transition(completed, OccurrenceTransition.MARK_EXECUTION_UNKNOWN)
    with pytest.raises(ValueError, match="terminal"):
        _ = apply_occurrence_transition(completed, OccurrenceTransition.MARK_COMPLETED)


def test_atomic_claim_rereads_custody_so_same_generation_freeze_is_rejected() -> None:
    store: OccurrenceStorePort = _InMemoryOccurrenceStore()
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=7))
    key = OccurrenceKey("sched-race", datetime(2026, 12, 12, 2, 0, tzinfo=UTC))

    preflight = evaluate_claim(key, store.read_occurrence(key), custody.read_custody("sched-race"))
    assert preflight.admitted is True

    custody.gate = CustodyGate(is_owner=True, frozen=True, owner_generation=7)
    res = store.claim_occurrence(key, custody_port=custody)
    assert res.inserted is False
    assert res.decision.admitted is False
    assert res.decision.reason is ClaimRejectionReason.FROZEN
    assert res.record is None
    assert store.read_occurrence(key) is None


def test_consumer_ports_prevent_duplicate_and_unknown_reexecution() -> None:
    store: OccurrenceStorePort = _InMemoryOccurrenceStore()
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=7))

    k_utc = OccurrenceKey("sched-42", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    k_sh = OccurrenceKey("sched-42", datetime(2026, 12, 12, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai")))

    claim_res = store.claim_occurrence(k_utc, custody_port=custody)
    assert claim_res.inserted is True
    assert claim_res.record == OccurrenceRecord(
        key=k_utc, state=OccurrenceState.CLAIMED, owner_generation=7
    )

    replay_claim = store.claim_occurrence(k_sh, custody_port=custody)
    assert replay_claim.inserted is False
    assert replay_claim.decision.reason is ClaimRejectionReason.ALREADY_CLAIMED
    assert replay_claim.record == claim_res.record

    unknown_res = store.transition_occurrence(
        k_utc, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, owner_generation=7
    )
    assert unknown_res.transitioned is True
    assert unknown_res.record.state is OccurrenceState.EXECUTION_UNKNOWN

    retry = store.claim_occurrence(k_utc, custody_port=custody)
    assert retry.inserted is False
    assert retry.decision.reason is ClaimRejectionReason.EXECUTION_UNKNOWN


def test_consumer_ports_prevent_completed_regression_and_stale_replay() -> None:
    store: OccurrenceStorePort = _InMemoryOccurrenceStore()
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=7))
    key = OccurrenceKey("sched-43", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))

    _ = store.claim_occurrence(key, custody_port=custody)
    unknown_res = store.transition_occurrence(
        key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, owner_generation=7
    )
    idempotent_unknown = store.transition_occurrence(
        key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, owner_generation=7
    )
    assert idempotent_unknown == TransitionStoreResult(
        record=unknown_res.record, transitioned=False
    )

    settled_res = store.transition_occurrence(
        key, OccurrenceTransition.MARK_COMPLETED, owner_generation=7
    )
    assert settled_res.transitioned is True
    assert settled_res.record.state is OccurrenceState.COMPLETED

    blocked_regression = store.transition_occurrence(
        key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, owner_generation=7
    )
    assert blocked_regression == TransitionStoreResult(
        record=settled_res.record, transitioned=False
    )
