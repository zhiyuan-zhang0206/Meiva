from __future__ import annotations

import json
import sqlite3
import sys
from asyncio import CancelledError, create_task
from asyncio import Event as AsyncEvent
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile
from threading import Event, Lock
from types import TracebackType
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    UnprovenFutureRouteError,
    WrongTargetError,
)
from base.agents.inbox.sqlite_store import read_inbound_fact, read_inbound_facts
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_link,
    signed_membership,
    signed_origin,
    signed_request,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    InvalidSignatureError,
    MembershipDocument,
    PeerContractError,
    RevokedNodeError,
)
from base.daemon.schedules import owner_definition, sqlite_store
from base.daemon.schedules.occurrence import (
    ClaimRejectionReason,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceTransition,
    TransitionRejectionReason,
)
from base.db.sqlite.write import write_transaction
from base.host.boundary.untyped import object_of
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
    OwnerTurnInput,
    OwnerTurnNotSubmittedError,
    OwnerTurnResult,
    OwnerTurnStatus,
)
from services.wake.schedule_manager.owner_local import OwnerScheduleRunner


@dataclass
class _Wake:
    callback: Callable[[UUID], None]
    calls: list[UUID] = field(default_factory=list[UUID])

    def wake(self, agent: UUID) -> None:
        self.callback(agent)
        self.calls.append(agent)


@dataclass
class _ObservedGate:
    mutex: Lock = field(default_factory=Lock)
    contender: Event = field(default_factory=Event)
    acquired: Event = field(default_factory=Event)
    resume: Event = field(default_factory=Event)
    pause_once: bool = False
    before_unlock: Callable[[], None] | None = None

    def __enter__(self) -> None:
        if not self.mutex.acquire(blocking=False):
            self.contender.set()
            _ = self.mutex.acquire()
        if self.pause_once:
            self.pause_once = False
            self.acquired.set()
            if not self.resume.wait(timeout=5):
                self.mutex.release()
                raise TimeoutError("test did not release the gate")

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if self.before_unlock is not None:
                check = self.before_unlock
                self.before_unlock = None
                check()
        finally:
            self.mutex.release()


def _allow(principal: OriginPrincipal, agent: UUID) -> bool:
    return principal.value == f"agent:{OTHER_AGENT}" and agent == AGENT


def _host(
    state: Path,
    node: str,
    *,
    admit_inbound: Callable[[OriginPrincipal, UUID], bool] = _allow,
    wake: Callable[[UUID], None] = lambda _agent: None,
    gate: AbstractContextManager[object] | None = None,
) -> OwnerLocalWrites:
    (state / str(AGENT)).mkdir(parents=True, exist_ok=True)
    (state / str(OTHER_AGENT)).mkdir(exist_ok=True)
    genesis = signed_membership()
    trust = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    owner_node = OwnerLocalNode(
        state,
        state / "node.db",
        log,
        node,
        darwin=False,
        timeout_s=0,
        commit_gate=Lock() if gate is None else gate,
    )
    host = OwnerLocalWrites(owner_node, admit_inbound=admit_inbound, waker=_Wake(wake))
    host.append_membership(genesis)
    source = signed_link(
        index=0,
        owner="laptop-air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    host.observe(OTHER_AGENT, (source,))
    return host


def _body(*, generation: int = 0, agent: UUID = AGENT) -> bytes:
    return json.dumps(
        {
            "agent": str(agent),
            "routed_generation": generation,
            "operation_key": "deliver-once",
            "kind": "chat",
            "content": "hello from another runner",
        }
    ).encode()


def _accept(host: OwnerLocalWrites, *, generation: int = 0):
    body = _body(generation=generation)
    return host.accept_peer(
        AGENT, signed_request(agent=OTHER_AGENT, audience=host.node.local_node, body=body), body
    )


def _datapath(state: Path) -> Path:
    return state / str(AGENT) / "agent.db"


def _seed_owner_schedules(
    path: Path, nominal: datetime, script: str
) -> owner_definition.OwnerScheduleDefinition:
    definition = owner_definition.OwnerScheduleDefinition(
        schedule_id=10,
        trigger_kind="at",
        script=script,
        timeout_seconds=20,
        next_launch_at=nominal,
        enabled=True,
        run_at=nominal,
        cron_expr=None,
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
    )
    with write_transaction(_datapath(path), darwin=False, timeout_s=0) as conn:
        owner_definition.install_owner_schedule_schema(conn)
        owner_definition.import_owner_schedule(conn, definition)
        for schedule_id, state in (
            (1, OccurrenceState.COMPLETED),
            (2, OccurrenceState.EXECUTION_UNKNOWN),
            (3, OccurrenceState.CLAIMED),
        ):
            owner_definition.import_owner_schedule(
                conn, definition.model_copy(update={"schedule_id": schedule_id})
            )
            sqlite_store.insert_occurrence(
                conn, OccurrenceRecord(OccurrenceKey(str(schedule_id), nominal), state, 0)
            )
    return definition


def test_owner_schedule_child_runs_offline_once_through_restart_and_handoff(tmp_path: Path) -> None:
    source_path, target_path = tmp_path / "source", tmp_path / "target"
    source, target = _host(source_path, "mini"), _host(target_path, "air")
    origin = signed_origin()
    source.activate(AGENT, (origin,))
    observed = tmp_path / "runs"
    nominal = datetime.now(UTC)
    definition = _seed_owner_schedules(
        source_path,
        nominal,
        f"from pathlib import Path\nwith Path({str(observed)!r}).open('a') as out:\n    out.write('ran\\n')\n",
    )
    home = tmp_path / "child-home"
    runner = OwnerScheduleRunner(
        host=source,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(home), "MEIVA_GATEWAY_URL": "http://127.0.0.1:9"},
        now=lambda: datetime.now(UTC),
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda agent, schedule_id, digest: (
            (agent, schedule_id, digest) == (AGENT, 10, definition.script_digest)
        ),
        preserve_unapproved=True,
    )

    def deny(_agent: UUID, _schedule: int, _digest: str) -> bool:
        return False

    assert replace(runner, permit_script=deny).run_due(AGENT, tmp_path) == ()
    held = OccurrenceKey("1", nominal)
    assert source.occurrence_store(AGENT).read_occurrence(held) == OccurrenceRecord(
        held, OccurrenceState.COMPLETED, 0
    )
    (started,) = runner.run_due(AGENT, tmp_path)
    assert started.settlement is not None and started.settlement.known_completed
    assert replace(runner).run_due(AGENT, tmp_path) == ()
    with write_transaction(_datapath(source_path), darwin=False, timeout_s=0) as conn:
        advanced = owner_definition.read_owner_schedule(conn, 10)
        assert advanced is not None and advanced.next_launch_at is None and not advanced.enabled
        assert owner_definition.read_owner_schedule(conn, 1) == definition.model_copy(
            update={"schedule_id": 1}
        )

    source.freeze_for_transfer(AGENT)
    assert runner.is_drained(AGENT)
    _ = copyfile(_datapath(source_path), _datapath(target_path))
    chain = (origin, signed_handoff(origin, "air"))
    source.observe(AGENT, chain)
    target.activate(AGENT, chain)
    assert replace(runner, host=target).run_due(AGENT, tmp_path) == ()
    states = tuple(
        target.occurrence_store(AGENT).read_occurrence(OccurrenceKey(str(schedule_id), nominal))
        for schedule_id in (10, 2, 3)
    )
    assert states == (
        OccurrenceRecord(OccurrenceKey("10", nominal), OccurrenceState.COMPLETED, 0),
        OccurrenceRecord(OccurrenceKey("2", nominal), OccurrenceState.EXECUTION_UNKNOWN, 0),
        OccurrenceRecord(OccurrenceKey("3", nominal), OccurrenceState.CLAIMED, 0),
    )
    assert observed.read_text() == "ran\n"


def _turn_request(content: str, *, generation: int = 0) -> InboundRequest:
    return InboundRequest(
        AGENT,
        generation,
        OriginPrincipal(f"agent:{OTHER_AGENT}"),
        OperationKey(content),
        "chat",
        content,
    )


def _turn_time() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _turn_result(content: str) -> OwnerTurnResult:
    return OwnerTurnResult(
        harness="claude_code",
        session_id="session-one",
        provider_turn_id=content,
        evidence_ref=f"confirmed:{content}",
        reply_ref=f"reply:{content}",
    )


def _publication_reference(state: Path, publication_id: int) -> bytes:
    with write_transaction(_datapath(state), darwin=False, timeout_s=0) as conn:
        row = object_of(
            conn.execute("SELECT id, content, runtime_source_key FROM agent_publications").fetchone
        )
        match row:
            case (int() as published, None, bytes() as key) if published == publication_id:
                return key
            case _:
                raise AssertionError(f"expected reference-only publication, got {row!r}")


async def test_owner_turn_claim_concurrent_delivery_and_freeze(tmp_path: Path) -> None:
    source = _host(tmp_path, "mini")
    source.activate(AGENT, (signed_origin(),))
    first_request = _turn_request("first")
    first = source.accept(first_request)
    _ = source.accept(_turn_request("second"))
    entered, finish = AsyncEvent(), AsyncEvent()
    attempts: list[OwnerTurnInput] = []

    async def execute(turn: OwnerTurnInput) -> OwnerTurnResult:
        attempts.append(turn)
        entered.set()
        _ = await finish.wait()
        return _turn_result(turn.inbound.content)

    async def resolve(agent: UUID, result: OwnerTurnResult) -> str:
        assert agent == AGENT
        assert result.reply_ref is not None
        return result.reply_ref

    runner = OwnerTurnExecutor(source, execute, _turn_time, resolve)
    (pending,) = runner.read_page(AGENT, limit=1)
    fact = pending.fact
    assert (pending.turn, fact.receipt, fact.content) == (None, first.receipt, "first")
    task = create_task(runner.run_next(AGENT))
    _ = await entered.wait()
    running = runner.read(AGENT, first.receipt.inbox_id)
    assert running is not None and running.status is OwnerTurnStatus.RUNNING
    expected_running = replace(pending, turn=running, timing=(_turn_time().isoformat(), None))
    assert runner.read_page(AGENT, limit=1) == (expected_running,)
    assert source.accept(first_request).receipt == first.receipt
    assert await runner.run_next(AGENT) is None
    source.freeze_for_transfer(AGENT)
    assert not runner.is_drained(AGENT)
    finish.set()
    completed = await task
    assert completed is not None and completed.status is OwnerTurnStatus.COMPLETED
    assert (
        completed.publication_id is not None
        and await runner.read_reply(AGENT, completed.inbox_id) == "reply:first"
    )
    assert runner.is_drained(AGENT)
    assert await runner.run_next(AGENT) is None
    source_key = _publication_reference(tmp_path, completed.publication_id)
    assert await runner.read_publication_reply(AGENT, source_key) == "reply:first"
    assert len(attempts) == 1


async def test_owner_turn_cold_resumes_on_new_owner_with_inherited_input(tmp_path: Path) -> None:
    source_path, target_path = tmp_path / "source", tmp_path / "target"
    source, target = _host(source_path, "mini"), _host(target_path, "air")
    origin = signed_origin()
    source.activate(AGENT, (origin,))
    first = source.accept(_turn_request("first"))
    second = source.accept(_turn_request("second"))
    attempts: list[OwnerTurnInput] = []

    async def execute(turn: OwnerTurnInput) -> OwnerTurnResult:
        attempts.append(turn)
        return _turn_result(turn.inbound.content)

    runner = OwnerTurnExecutor(source, execute, _turn_time)
    completed = await runner.run_next(AGENT)
    assert completed is not None and completed.result is not None
    source.freeze_for_transfer(AGENT)

    _ = copyfile(_datapath(source_path), _datapath(target_path))
    chain = (origin, signed_handoff(origin, "air"))
    source.observe(AGENT, chain)
    with pytest.raises(NotCurrentOwnerError):
        _ = await runner.run_next(AGENT)
    target.activate(AGENT, chain)
    reopened = OwnerTurnExecutor(target, execute, _turn_time)
    assert reopened.recover(AGENT) is None
    assert reopened.read(AGENT, first.receipt.inbox_id) == completed
    resumed = await reopened.run_next(AGENT)
    assert resumed is not None and resumed.inbox_id == second.receipt.inbox_id
    assert resumed.generation == 1 and attempts[1].inbound.receipt.generation == 0
    assert attempts[0].previous is None and attempts[1].previous == completed.result
    assert await reopened.run_next(AGENT) is None and len(attempts) == 2


async def test_owner_turn_restart_requires_reconciliation_before_more_execution(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    first = host.accept(_turn_request("interrupted")).receipt
    second = host.accept(_turn_request("next")).receipt

    async def interrupted(_turn: OwnerTurnInput) -> OwnerTurnResult:
        raise CancelledError

    earlier = OwnerTurnExecutor(host, interrupted, _turn_time)
    with pytest.raises(CancelledError):
        _ = await earlier.run_next(AGENT)
    assert not earlier.is_drained(AGENT)

    async def rejected(turn: OwnerTurnInput) -> OwnerTurnResult:
        assert turn.inbound.receipt == second
        raise OwnerTurnNotSubmittedError("provider never started")

    restarted = OwnerTurnExecutor(host, rejected, _turn_time)
    recovered = restarted.recover(AGENT)
    assert recovered is not None and recovered.status is OwnerTurnStatus.RECONCILIATION_REQUIRED
    assert recovered.failure_reason is OwnerTurnFailure.DAEMON_RESTART
    assert restarted.recover(AGENT) is None and restarted.is_drained(AGENT)
    assert await restarted.run_next(AGENT) is None
    assert restarted.read(AGENT, second.inbox_id) is None
    proven = restarted.reconcile(
        AGENT, first.inbox_id, proven_outcome=OwnerTurnFailure.NOT_SUBMITTED
    )
    assert proven.status is OwnerTurnStatus.FAILED and proven.inbox_id == first.inbox_id
    next_turn = await restarted.run_next(AGENT)
    assert next_turn is not None and next_turn.status is OwnerTurnStatus.FAILED
    assert next_turn.failure_reason is OwnerTurnFailure.NOT_SUBMITTED


async def test_owner_turn_settlement_rolls_back_reply_with_failed_journal_update(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    receipt = host.accept(_turn_request("first")).receipt
    result = _turn_result("first")

    async def execute(_turn: OwnerTurnInput) -> OwnerTurnResult:
        with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
            _ = conn.execute("""
                CREATE TRIGGER fail_settlement BEFORE UPDATE ON owner_turns
                WHEN NEW.status = 'completed'
                BEGIN SELECT RAISE(ABORT, 'settlement fault'); END
            """)
        return result

    executor = OwnerTurnExecutor(host, execute, _turn_time)
    with pytest.raises(sqlite3.IntegrityError, match="settlement fault"):
        _ = await executor.run_next(AGENT)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT id FROM agent_publications").fetchall() == []
        _ = conn.execute("DROP TRIGGER fail_settlement")
    running = executor.read(AGENT, receipt.inbox_id)
    assert running is not None and running.status is OwnerTurnStatus.RUNNING
    assert executor.recover(AGENT) is not None
    recovered = executor.reconcile(AGENT, receipt.inbox_id, proven_outcome=result)
    assert recovered.status is OwnerTurnStatus.COMPLETED and recovered.publication_id is not None
    assert await executor.run_next(AGENT) is None


def test_signed_inbound_wakes_after_commit_and_replays(tmp_path: Path) -> None:
    def check_committed(agent: UUID) -> None:
        assert agent == AGENT
        with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
            assert conn.execute("SELECT content FROM owner_inbox").fetchall() == [
                ("hello from another runner",)
            ]
            assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (1,)

    host = _host(tmp_path, "mini", wake=check_committed)
    host.activate(AGENT, (signed_origin(),))
    first = _accept(host)
    replay = _accept(host)
    assert first.inserted and not replay.inserted and first.receipt == replay.receipt
    assert isinstance(host.waker, _Wake) and host.waker.calls == [AGENT, AGENT]
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT inbox_operation_id FROM owner_inbox_receipts").fetchone() == (
            first.receipt.inbox_operation_id,
        )
        (fact,) = read_inbound_facts(conn, AGENT, after_id=0, limit=1)
        assert fact.receipt == first.receipt and fact.content == "hello from another runner"
        assert read_inbound_fact(conn, AGENT, first.receipt.inbox_id) == fact
        assert read_inbound_fact(conn, AGENT, first.receipt.inbox_id + 1) is None
        assert read_inbound_facts(conn, AGENT, after_id=first.receipt.inbox_id, limit=1) == []
        with pytest.raises(ValueError, match="identity does not match"):
            _ = read_inbound_fact(conn, OTHER_AGENT, first.receipt.inbox_id)
    body = _body()
    envelope = signed_request(agent=OTHER_AGENT, body=body)
    with pytest.raises(InvalidSignatureError):
        _ = host.accept_peer(AGENT, envelope, _body(generation=1))
    lookup = signed_request(agent=OTHER_AGENT, body=body, action="inbox.lookup")
    with pytest.raises(PeerContractError, match="another node or action"):
        _ = host.accept_peer(AGENT, lookup, body)


def test_retry_after_wake_failure_recovers_receipt_and_wakes_again(tmp_path: Path) -> None:
    attempts: list[UUID] = []

    def wake(agent: UUID) -> None:
        attempts.append(agent)
        if len(attempts) == 1:
            raise OSError("wake interrupted")

    host = _host(tmp_path, "mini", wake=wake)
    host.activate(AGENT, (signed_origin(),))
    with pytest.raises(OSError, match="wake interrupted"):
        _ = _accept(host)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (1,)
    replay = _accept(replace(host))
    assert not replay.inserted
    assert attempts == [AGENT, AGENT]


def test_receipt_write_failure_rolls_back_inbox_and_skips_wake(tmp_path: Path) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        _ = conn.execute("""
            CREATE TRIGGER force_receipt_failure BEFORE INSERT ON owner_inbox_receipts
            BEGIN
                SELECT RAISE(ABORT, 'receipt write failed');
            END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="receipt write failed"):
        _ = _accept(host)
    assert isinstance(host.waker, _Wake) and not host.waker.calls
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT count(*) FROM owner_inbox").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (0,)


def test_wrong_target_and_unapproved_or_future_route_do_not_read_receipts(tmp_path: Path) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        _ = conn.execute("DROP TABLE owner_inbox_receipts")

    with pytest.raises(UnprovenFutureRouteError):
        _ = _accept(host, generation=1)

    wrong = _body(agent=OTHER_AGENT)
    with pytest.raises(WrongTargetError):
        _ = host.accept_peer(AGENT, signed_request(agent=OTHER_AGENT, body=wrong), wrong)

    def deny(_principal: OriginPrincipal, _agent: UUID) -> bool:
        return False

    denied = replace(host, admit_inbound=deny)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = _accept(denied)


def test_unknown_durable_status_rejects_before_receipt_read(tmp_path: Path) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        _ = conn.execute("UPDATE owner_authority SET status = 'unknown'")
        _ = conn.execute("DROP TABLE owner_inbox_receipts")
    with pytest.raises(ValueError, match="unknown"):
        _ = _accept(host)


def test_frozen_owner_cannot_read_receipt_or_occurrence(tmp_path: Path) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    _ = _accept(host)
    key = OccurrenceKey("plan", datetime(2026, 12, 12, tzinfo=UTC))
    store = host.occurrence_store(AGENT)
    assert store.read_occurrence(key) is None
    assert store.claim_occurrence(key).inserted
    assert store.read_occurrence(key) is not None
    host.freeze_for_transfer(AGENT)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        _ = conn.execute("DROP TABLE owner_inbox_receipts")
        _ = conn.execute("DROP TABLE schedule_occurrences")
    with pytest.raises(AgentFrozenError):
        _ = _accept(host)
    assert store.claim_occurrence(key).decision.reason is ClaimRejectionReason.FROZEN
    with pytest.raises(AgentFrozenError):
        _ = store.read_occurrence(key)
    result = store.transition_occurrence(
        key, OccurrenceTransition.MARK_COMPLETED, expected_generation=1
    )
    assert result.decision.reason is TransitionRejectionReason.FROZEN
    assert result.record is None


def test_handoff_replays_on_new_local_head_and_keeps_terminal_occurrence(tmp_path: Path) -> None:
    old_path, new_path = tmp_path / "mini", tmp_path / "air"
    old, new = _host(old_path, "mini"), _host(new_path, "air")
    origin = signed_origin()
    old.activate(AGENT, (origin,))
    original = _accept(old).receipt
    key = OccurrenceKey("plan", datetime(2026, 12, 12, tzinfo=UTC))
    assert old.claim_occurrence(AGENT, key).inserted
    old.freeze_for_transfer(AGENT)
    done = old.occurrence_store(AGENT, settle_while_frozen=True).transition_occurrence(
        key, OccurrenceTransition.MARK_COMPLETED, expected_generation=0
    )
    assert done.record is not None and done.record.state is OccurrenceState.COMPLETED
    _ = copyfile(_datapath(old_path), _datapath(new_path))
    with pytest.raises(NotCurrentOwnerError):
        _ = _accept(new)
    assert new.claim_occurrence(AGENT, key).decision.reason is ClaimRejectionReason.NOT_OWNER
    not_owner = new.occurrence_store(AGENT).transition_occurrence(
        key, OccurrenceTransition.MARK_COMPLETED, expected_generation=1
    )
    assert not_owner.decision.reason is TransitionRejectionReason.NOT_OWNER
    assert not_owner.record is None

    chain = (origin, signed_handoff(origin, "air"))
    old.observe(AGENT, chain)
    with pytest.raises(NotCurrentOwnerError, match="re-route"):
        _ = _accept(old)
    new.activate(AGENT, chain)
    replay = _accept(new)
    assert replay.receipt == original and not replay.inserted
    with write_transaction(_datapath(new_path), darwin=False, timeout_s=0) as conn:
        fact = read_inbound_fact(conn, AGENT, original.inbox_id)
        assert fact is not None and fact.receipt.inbox_operation_id == original.inbox_operation_id
    repeated = new.claim_occurrence(AGENT, key)
    assert repeated.decision.reason is ClaimRejectionReason.ALREADY_COMPLETED
    stale = new.transition_occurrence(
        AGENT, key, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, expected_generation=0
    )
    assert stale.decision.reason is TransitionRejectionReason.GENERATION_MISMATCH
    assert stale.record is not None and stale.record.state is OccurrenceState.COMPLETED


def test_revoked_sender_is_rejected_before_replay(tmp_path: Path) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    _ = _accept(host)
    genesis = verify_document(signed_membership()).revision
    host.append_membership(
        signed_membership(version=2, previous=genesis, revoked=frozenset({"laptop-air"}))
    )
    with pytest.raises(RevokedNodeError):
        _ = _accept(host)


def _revocation() -> MembershipDocument:
    genesis = verify_document(signed_membership()).revision
    return signed_membership(version=2, previous=genesis, revoked=frozenset({"laptop-air"}))


def test_inflight_inbound_commits_before_waiting_revocation(tmp_path: Path) -> None:
    entered, release = Event(), Event()

    def suspend_admission(principal: OriginPrincipal, agent: UUID) -> bool:
        entered.set()
        assert release.wait(timeout=5)
        return _allow(principal, agent)

    gate = _ObservedGate()
    host = _host(tmp_path, "mini", admit_inbound=suspend_admission, gate=gate)
    host.activate(AGENT, (signed_origin(),))
    membership_writer = OwnerLocalWrites(host.node, host.admit_inbound, host.waker)

    def revoke_and_check_receipt() -> None:
        membership_writer.append_membership(_revocation())
        with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
            assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (1,)

    with ThreadPoolExecutor(max_workers=2) as pool:
        incoming = pool.submit(_accept, host)
        try:
            assert entered.wait(timeout=5)
            revocation = pool.submit(revoke_and_check_receipt)
            assert gate.contender.wait(timeout=5)
            assert not revocation.done()
        finally:
            release.set()
        assert incoming.result(timeout=5).inserted
        revocation.result(timeout=5)

    reopened = replace(host)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (1,)
    with pytest.raises(RevokedNodeError):
        _ = _accept(reopened)


def test_inbound_waiting_on_membership_uses_committed_revocation(tmp_path: Path) -> None:
    gate = _ObservedGate()
    host = _host(tmp_path, "mini", gate=gate)
    host.activate(AGENT, (signed_origin(),))
    membership_writer = OwnerLocalWrites(host.node, host.admit_inbound, host.waker)

    def check_committed_membership() -> None:
        with write_transaction(host.node.node_database, darwin=False, timeout_s=0) as conn:
            committed = host.node.membership.read(conn)
            assert committed is not None and committed.revision.version == 2

    gate.pause_once = True
    gate.before_unlock = check_committed_membership
    with ThreadPoolExecutor(max_workers=2) as pool:
        revocation = pool.submit(membership_writer.append_membership, _revocation())
        try:
            assert gate.acquired.wait(timeout=5)
            incoming = pool.submit(_accept, host)
            assert gate.contender.wait(timeout=5)
            assert not incoming.done()
        finally:
            gate.resume.set()
        revocation.result(timeout=5)
        with pytest.raises(RevokedNodeError):
            _ = incoming.result(timeout=5)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT count(*) FROM owner_inbox_receipts").fetchone() == (0,)


def test_settlement_checks_the_handle_generation_against_the_committed_claim(
    tmp_path: Path,
) -> None:
    previous = _host(tmp_path / "mini", "mini")
    current = _host(tmp_path / "air", "air")
    origin = signed_origin()
    previous.activate(AGENT, (origin,))
    key = OccurrenceKey("plan", datetime(2026, 12, 12, tzinfo=UTC))
    stale_claim = previous.claim_occurrence(AGENT, key)
    assert stale_claim.record is not None

    previous.freeze_for_transfer(AGENT)
    chain = (origin, signed_handoff(origin, "air"))
    previous.observe(AGENT, chain)
    current.activate(AGENT, chain)
    store = current.occurrence_store(AGENT)
    current_claim = store.claim_occurrence(key)
    assert current_claim.record is not None
    assert current_claim.record.owner_generation == stale_claim.record.owner_generation + 1

    stale = store.transition_occurrence(
        key,
        OccurrenceTransition.MARK_COMPLETED,
        expected_generation=stale_claim.record.owner_generation,
    )
    assert stale.decision.reason is TransitionRejectionReason.GENERATION_MISMATCH
    assert not stale.transitioned
    assert stale.record == current_claim.record
    assert store.read_occurrence(key) == current_claim.record

    settled = store.transition_occurrence(
        key,
        OccurrenceTransition.MARK_COMPLETED,
        expected_generation=current_claim.record.owner_generation,
    )
    assert settled.transitioned and settled.record is not None
    assert settled.record.state is OccurrenceState.COMPLETED


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("UPDATE owner_inbox SET content = 'changed'", "request digest does not match"),
        ("UPDATE owner_inbox SET kind = 'changed'", "request digest does not match"),
        ("UPDATE owner_inbox SET payload_json = '{}'", "request digest does not match"),
        ("UPDATE owner_inbox SET principal = 'agent:another'", "principal does not match"),
        ("DELETE FROM owner_inbox", "incomplete or malformed"),
        ("DELETE FROM owner_inbox_receipts", "incomplete or malformed"),
    ],
    ids=["content", "kind", "metadata", "principal", "missing-input", "missing-receipt"],
)
def test_damaged_inbox_pair_rejects_single_read_page_and_replay(
    tmp_path: Path, mutation: str, error: str
) -> None:
    host = _host(tmp_path, "mini")
    host.activate(AGENT, (signed_origin(),))
    receipt = _accept(host).receipt

    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        _ = conn.execute(mutation)
        rows = conn.execute(
            "SELECT (SELECT COUNT(*) FROM owner_inbox), (SELECT COUNT(*) FROM owner_inbox_receipts)"
        )
        counts = object_of(rows.fetchone)
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        with pytest.raises(ValueError, match=error):
            _ = read_inbound_fact(conn, AGENT, receipt.inbox_id)
        with pytest.raises(ValueError, match=error):
            _ = read_inbound_facts(conn, AGENT, after_id=0, limit=1)
    with pytest.raises(ValueError, match=error):
        _ = _accept(host)

    assert isinstance(host.waker, _Wake) and host.waker.calls == [AGENT]
    with write_transaction(_datapath(tmp_path), darwin=False, timeout_s=0) as conn:
        assert (
            conn.execute(
                "SELECT (SELECT COUNT(*) FROM owner_inbox), "
                "(SELECT COUNT(*) FROM owner_inbox_receipts)"
            ).fetchone()
            == counts
        )
