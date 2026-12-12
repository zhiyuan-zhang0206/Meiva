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
    ScheduleCustodyPort,
    TransitionStoreResult,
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

    def claim_occurrence(self, record: OccurrenceRecord) -> ClaimStoreResult:
        slot = record.key.as_tuple()
        existing = self._records.get(slot)
        if existing is not None:
            return ClaimStoreResult(record=existing, inserted=False)
        if record.state is not OccurrenceState.CLAIMED:
            raise ValueError("initial claim must be in CLAIMED state")
        self._records[slot] = record
        return ClaimStoreResult(record=record, inserted=True)

    def transition_occurrence(
        self,
        record: OccurrenceRecord,
        *,
        expected_state: OccurrenceState,
    ) -> TransitionStoreResult:
        slot = record.key.as_tuple()
        current = self._records.get(slot)
        if current is None:
            raise ValueError("cannot transition missing occurrence")
        if (
            current.state is not expected_state
            or current.owner_generation != record.owner_generation
        ):
            return TransitionStoreResult(record=current, transitioned=False)
        self._records[slot] = record
        return TransitionStoreResult(record=record, transitioned=True)


class _StaticCustody:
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


def test_completed_occurrence_cannot_regress_to_unknown() -> None:
    key = OccurrenceKey("sched-1", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    completed = OccurrenceRecord(key=key, state=OccurrenceState.COMPLETED, owner_generation=1)
    with pytest.raises(ValueError, match="completed"):
        _ = mark_execution_unknown(completed)


def test_consumer_ports_prevent_duplicate_and_unknown_reexecution() -> None:
    store: OccurrenceStorePort = _InMemoryOccurrenceStore()
    custody_port: ScheduleCustodyPort = _StaticCustody(
        CustodyGate(is_owner=True, frozen=False, owner_generation=7)
    )

    k_utc = OccurrenceKey("sched-42", datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    k_sh = OccurrenceKey("sched-42", datetime(2026, 12, 12, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai")))

    first = evaluate_claim(
        k_utc, store.read_occurrence(k_utc), custody_port.read_custody("sched-42")
    )
    assert first.admitted and first.next_record is not None
    claim_res = store.claim_occurrence(first.next_record)
    assert claim_res == ClaimStoreResult(record=first.next_record, inserted=True)

    replay_claim = store.claim_occurrence(first.next_record)
    assert replay_claim == ClaimStoreResult(record=first.next_record, inserted=False)

    dup = evaluate_claim(k_sh, store.read_occurrence(k_sh), custody_port.read_custody("sched-42"))
    assert dup.admitted is False
    assert dup.reason is ClaimRejectionReason.ALREADY_CLAIMED

    unknown_record = mark_execution_unknown(first.next_record)
    trans_res = store.transition_occurrence(unknown_record, expected_state=OccurrenceState.CLAIMED)
    assert trans_res == TransitionStoreResult(record=unknown_record, transitioned=True)

    stale_trans = store.transition_occurrence(
        unknown_record, expected_state=OccurrenceState.CLAIMED
    )
    assert stale_trans == TransitionStoreResult(record=unknown_record, transitioned=False)

    retry = evaluate_claim(
        k_utc, store.read_occurrence(k_utc), custody_port.read_custody("sched-42")
    )
    assert retry.admitted is False
    assert retry.reason is ClaimRejectionReason.EXECUTION_UNKNOWN

    frozen_custody = _StaticCustody(CustodyGate(is_owner=True, frozen=True, owner_generation=7))
    next_slot = OccurrenceKey("sched-42", datetime(2026, 12, 12, 1, 0, tzinfo=UTC))
    blocked = evaluate_claim(
        next_slot, store.read_occurrence(next_slot), frozen_custody.read_custody("sched-42")
    )
    assert blocked.admitted is False
    assert blocked.reason is ClaimRejectionReason.FROZEN

    settled = mark_completed(unknown_record)
    settled_res = store.transition_occurrence(
        settled, expected_state=OccurrenceState.EXECUTION_UNKNOWN
    )
    assert settled_res == TransitionStoreResult(record=settled, transitioned=True)
