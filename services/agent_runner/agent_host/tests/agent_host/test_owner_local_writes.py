from __future__ import annotations

import json
import sqlite3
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
    NotCurrentOwnerError,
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
from base.daemon.schedules.occurrence import (
    ClaimRejectionReason,
    OccurrenceKey,
    OccurrenceState,
    OccurrenceTransition,
    TransitionRejectionReason,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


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
    done = old.transition_occurrence(
        AGENT, key, OccurrenceTransition.MARK_COMPLETED, expected_generation=0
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

    old.freeze_for_transfer(AGENT)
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
