from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.incarnation.identity import build_agent_uuid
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
    TransitionRejectionReason,
    TransitionStoreResult,
    evaluate_claim,
    evaluate_transition,
)
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from services.wake.schedule_manager import gated_launch, runner
from services.wake.schedule_manager.gated_launch import (
    FixedScheduleLaunchRequest,
    GatedChildHandle,
    dispatch_gated_occurrence,
)
from services.wake.schedule_manager.occurrence_consumer import settle_occurrence
from services.wake.schedule_manager.run_custody import ClaimReadState, read_run_claim

_AGENT_A = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=b"\x01" * 10)
_AGENT_B = build_agent_uuid(timestamp_ms=1_700_000_000_001, random_bytes=b"\x02" * 10)
_REPO_ROOT = Path(__file__).resolve().parents[4]


class _MutableCustody:
    def __init__(self, gate: CustodyGate) -> None:
        self.gate = gate

    def read_custody(self, schedule_id: str) -> CustodyGate:
        return self.gate


class _AgentOccurrenceStore:
    def __init__(
        self,
        custody: ScheduleCustodyPort,
        gate: threading.Lock,
        records: dict[tuple[str, str], OccurrenceRecord],
    ) -> None:
        self._custody = custody
        self._gate = gate
        self._records = records

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        return self._records.get(key.as_tuple())

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        with self._gate:
            return self.claim_locked(key)

    def claim_locked(self, key: OccurrenceKey) -> ClaimStoreResult:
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
        with self._gate:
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


class _MultiAgentHost:
    def __init__(self, custody: ScheduleCustodyPort) -> None:
        self._custody = custody
        self._gate = threading.Lock()
        self._stores: dict[UUID, dict[tuple[str, str], OccurrenceRecord]] = {
            _AGENT_A: {},
            _AGENT_B: {},
        }

    def occurrence_store(
        self, agent: UUID, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort:
        del settle_while_frozen
        return _AgentOccurrenceStore(self._custody, self._gate, self._stores[agent])

    def start_occurrence[Run](
        self,
        agent: UUID,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]:
        del admitted_at
        with self._gate:
            store = _AgentOccurrenceStore(self._custody, self._gate, self._stores[agent])
            claim = store.claim_locked(key)
            if not claim.inserted or claim.record is None:
                return claim, None
            return claim, start(claim.record)


def _request_for(
    tmp_path: Path,
    *,
    agent_id: UUID = _AGENT_A,
    key: OccurrenceKey,
    schedule_id: int,
    run_id: int,
    mode: str,
) -> FixedScheduleLaunchRequest[UUID]:
    work_dir = tmp_path / f"sched-{schedule_id}"
    outcome_path = work_dir / f"outcome-{run_id}.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    return FixedScheduleLaunchRequest(
        owner=agent_id,
        occurrence_key=key,
        schedule_id=schedule_id,
        run_id=run_id,
        work_dir=work_dir,
        command_prefix=(
            sys.executable,
            "-m",
            "services.wake.schedule_manager.tests.gated_child_probe",
            str(outcome_path),
            mode,
            str(run_id),
        ),
        env=env,
        deadline=datetime.now(UTC) + timedelta(seconds=30),
        outcome_path=outcome_path,
    )


def test_only_bound_dispatch_entry_is_public() -> None:
    assert gated_launch.__all__ == [
        "FixedScheduleLaunchRequest",
        "GatedChildHandle",
        "GatedChildSettlement",
        "GatedOccurrenceDispatchResult",
        "OccurrenceHostPort",
        "dispatch_gated_occurrence",
    ]


def test_dispatch_binds_same_agent_store_and_isolates_sibling_agent(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("101", datetime(2026, 12, 12, 8, 0, tzinfo=UTC))
    req = _request_for(tmp_path, agent_id=_AGENT_A, key=key, schedule_id=101, run_id=1, mode="ok")

    res = dispatch_gated_occurrence(
        host,
        req,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
    )
    assert res.launched is True
    assert res.settlement is not None
    assert res.settlement.known_completed is True
    assert host.occurrence_store(_AGENT_A).read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.COMPLETED, owner_generation=1
    )
    assert host.occurrence_store(_AGENT_B).read_occurrence(key) is None
    assert read_run_claim(req.work_dir, 101, 1).state is ClaimReadState.PRESENT

    dup_req = _request_for(
        tmp_path, agent_id=_AGENT_A, key=key, schedule_id=101, run_id=2, mode="ok"
    )
    dup = dispatch_gated_occurrence(
        host,
        dup_req,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
    )
    assert dup.launched is False
    assert dup.claim.decision.reason is ClaimRejectionReason.ALREADY_COMPLETED
    assert not dup_req.outcome_path.exists()


def test_late_stale_run_outcome_on_same_path_does_not_mark_silent_exit_0_completed(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("104", datetime(2026, 12, 12, 8, 30, tzinfo=UTC))
    req = _request_for(tmp_path, key=key, schedule_id=104, run_id=2, mode="silent_ok")
    req.work_dir.mkdir(parents=True, exist_ok=True)
    _ = req.outcome_path.write_text(
        json.dumps({"ok": True, "returncode": 0, "timed_out": False, "run_id": 1}) + "\n",
        encoding="utf-8",
    )

    def _late_stale_write(_handle: GatedChildHandle) -> None:
        _ = req.outcome_path.write_text(
            json.dumps({"ok": True, "returncode": 0, "timed_out": False, "run_id": 1}) + "\n",
            encoding="utf-8",
        )

    res = dispatch_gated_occurrence(
        host,
        req,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
        before_gate_release=_late_stale_write,
    )
    assert res.launched is True
    assert res.settlement is not None
    assert res.settlement.returncode == 0
    assert res.settlement.known_completed is False
    assert host.occurrence_store(_AGENT_A).read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=1
    )


def test_timeout_kills_entire_process_group_so_grandchild_cannot_write_late_marker(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=4))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("105", datetime(2026, 12, 12, 9, 30, tzinfo=UTC))
    req = _request_for(tmp_path, key=key, schedule_id=105, run_id=1, mode="grandchild_hang")
    marker_path = req.outcome_path.with_suffix(".marker")

    res = dispatch_gated_occurrence(
        host,
        req,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=0.1,
    )
    assert res.launched is True
    assert res.settlement is not None
    assert res.settlement.timed_out is True
    assert res.settlement.known_completed is False
    assert host.occurrence_store(_AGENT_A).read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=4
    )

    time.sleep(0.35)
    assert not marker_path.exists()


def test_pre_release_failure_kills_gated_child_clears_run_claim_and_never_redispatches(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=2))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("102", datetime(2026, 12, 12, 9, 0, tzinfo=UTC))
    req = _request_for(tmp_path, key=key, schedule_id=102, run_id=1, mode="ok")

    def _fail_before_release(_handle: GatedChildHandle) -> None:
        raise RuntimeError("parent crashed before releasing 1-byte gate")

    with pytest.raises(RuntimeError, match="before releasing"):
        _ = dispatch_gated_occurrence(
            host,
            req,
            process_control=SYSTEM_PROCESS_CONTROL,
            wait_timeout_s=5.0,
            before_gate_release=_fail_before_release,
        )

    assert not req.outcome_path.exists()
    assert read_run_claim(req.work_dir, 102, 1).state is ClaimReadState.ABSENT
    store = host.occurrence_store(_AGENT_A)
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.CLAIMED, owner_generation=2
    )

    settled = settle_occurrence(store, key, expected_generation=2, known_completed=False)
    assert settled.transitioned is True
    assert store.read_occurrence(key) == OccurrenceRecord(
        key=key, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=2
    )

    retry = dispatch_gated_occurrence(
        host,
        _request_for(tmp_path, key=key, schedule_id=102, run_id=2, mode="ok"),
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
    )
    assert retry.launched is False
    assert retry.claim.decision.reason is ClaimRejectionReason.EXECUTION_UNKNOWN


def test_post_release_crash_marks_execution_unknown_and_freeze_blocks_new_launch(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=3))
    host = _MultiAgentHost(custody)
    k_crash = OccurrenceKey("103", datetime(2026, 12, 12, 10, 0, tzinfo=UTC))
    req_crash = _request_for(tmp_path, key=k_crash, schedule_id=103, run_id=1, mode="fail")

    res = dispatch_gated_occurrence(
        host,
        req_crash,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
    )
    assert res.launched is True
    assert res.settlement is not None
    assert res.settlement.known_completed is False
    assert res.settlement.returncode == 1
    assert host.occurrence_store(_AGENT_A).read_occurrence(k_crash) == OccurrenceRecord(
        key=k_crash, state=OccurrenceState.EXECUTION_UNKNOWN, owner_generation=3
    )

    custody.gate = CustodyGate(is_owner=True, frozen=True, owner_generation=3)
    k_frozen = OccurrenceKey("103", datetime(2026, 12, 12, 11, 0, tzinfo=UTC))
    req_frozen = _request_for(tmp_path, key=k_frozen, schedule_id=103, run_id=2, mode="ok")
    blocked = dispatch_gated_occurrence(
        host,
        req_frozen,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
    )
    assert blocked.launched is False
    assert blocked.claim.decision.reason is ClaimRejectionReason.FROZEN
    assert not req_frozen.outcome_path.exists()


def test_atomic_expected_generation_rejects_stale_handle_when_record_replaced_before_settle(
    tmp_path: Path,
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=1))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("106", datetime(2026, 12, 12, 12, 0, tzinfo=UTC))
    req = _request_for(tmp_path, key=key, schedule_id=106, run_id=1, mode="ok")
    new_gen_record = OccurrenceRecord(key=key, state=OccurrenceState.CLAIMED, owner_generation=2)

    def _replace_record_mid_flight(_handle: GatedChildHandle) -> None:
        custody.gate = CustodyGate(is_owner=True, frozen=False, owner_generation=2)
        host._stores[_AGENT_A][key.as_tuple()] = new_gen_record

    res = dispatch_gated_occurrence(
        host,
        req,
        process_control=SYSTEM_PROCESS_CONTROL,
        wait_timeout_s=5.0,
        before_gate_release=_replace_record_mid_flight,
    )
    assert res.launched is True
    assert res.settlement is not None
    assert res.settlement.transition is not None
    assert res.settlement.transition.transitioned is False
    assert (
        res.settlement.transition.decision.reason is TransitionRejectionReason.GENERATION_MISMATCH
    )
    assert host.occurrence_store(_AGENT_A).read_occurrence(key) == new_gen_record


def test_runner_outcome_writer_includes_matching_run_id(tmp_path: Path) -> None:
    outcome_path = tmp_path / "outcome-7.json"
    runner.write_single_round_outcome(
        outcome_path,
        ok=True,
        returncode=0,
        timed_out=False,
        note=None,
        run_id=7,
    )
    assert gated_launch.read_outcome_ok(outcome_path, expected_run_id=7) is True
    assert gated_launch.read_outcome_ok(outcome_path, expected_run_id=8) is False
    substituted = tmp_path / "substituted.json"
    substituted.symlink_to(outcome_path)
    assert gated_launch.read_outcome_ok(substituted, expected_run_id=7) is False


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("known_failure", OccurrenceState.COMPLETED),
        ("mismatched_failure", OccurrenceState.EXECUTION_UNKNOWN),
    ],
)
def test_supervised_failure_requires_agreement_between_outcome_and_exit(
    tmp_path: Path, mode: str, expected: OccurrenceState
) -> None:
    custody = _MutableCustody(CustodyGate(is_owner=True, frozen=False, owner_generation=2))
    host = _MultiAgentHost(custody)
    key = OccurrenceKey("111", datetime(2026, 8, 10, tzinfo=UTC))
    request = _request_for(tmp_path, key=key, schedule_id=111, run_id=9, mode=mode)
    result = dispatch_gated_occurrence(
        host, request, process_control=SYSTEM_PROCESS_CONTROL, wait_timeout_s=5
    )
    assert result.launched
    assert result.settlement is not None
    assert result.settlement.known_completed is (expected is OccurrenceState.COMPLETED)
    occurrence = host.occurrence_store(_AGENT_A).read_occurrence(key)
    assert occurrence is not None and occurrence.state is expected
    assert gated_launch.read_outcome_ok(request.outcome_path, expected_run_id=9) is False
