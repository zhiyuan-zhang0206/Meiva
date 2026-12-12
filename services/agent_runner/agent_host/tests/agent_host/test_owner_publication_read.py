import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
)
from base.agents.to_user.delivery.read_state import PublicationReadState
from base.agents.to_user.delivery.sqlite_store import append_publication_content
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.publication_read_ack import sign_publication_read_ack
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    InvalidSignatureError,
    UserIngressNotAuthorizedError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    ReadStateAction,
    UserOriginRequest,
    canonical_read_state_body,
    verify_user_origin,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_outbox import PublicationOutboxAttemptError

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"publication read state must not wake agent {agent}")


def _host(path: Path, *, node_id: str = "mini") -> tuple[OwnerLocalWrites, ClusterTrust]:
    (path / str(AGENT)).mkdir(parents=True)
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini", "laptop-air"}))
    trust = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = OwnerLocalNode(path, path / "node.db", log, node_id, False, 0, Lock())
    writes = OwnerLocalWrites(node, lambda _principal, _target: False, _Wake())
    writes.append_membership(genesis)
    return writes, trust


def _request(
    trust: ClusterTrust,
    action: ReadStateAction,
    body: bytes,
    *,
    generation: int = 0,
    ingress: str = "laptop-air",
) -> UserOriginRequest:
    unsigned = UserOriginRequest(
        CLUSTER,
        ingress,
        "mini",
        "cluster",
        "administrator",
        AGENT,
        generation,
        action,
        "read-state-once",
        body_digest(body),
        trust.revision.version,
        trust.revision.digest,
        b"",
    )
    return replace(unsigned, signature=KEYS[ingress].sign(unsigned.signing_bytes()))


def test_owner_fences_replay_and_reuses_business_key_after_handoff(tmp_path: Path) -> None:
    writes, trust = _host(tmp_path)
    origin = signed_origin("mini")
    writes.activate(AGENT, (origin,))
    action = ReadStateAction.MARK
    body = canonical_read_state_body(action)
    request = _request(trust, action, body)
    first = writes.update_publication_read_state(AGENT, request, body, action=action)
    assert first.manual_unread_revision == 1
    assert (
        writes.update_publication_read_state(
            AGENT, _request(trust, action, body, ingress="mini"), body, action=action
        )
        == first
    )
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = writes.update_publication_read_state(
            AGENT, _request(trust, action, body, ingress="air"), body, action=action
        )
    with pytest.raises(InvalidSignatureError):
        _ = writes.update_publication_read_state(AGENT, request, b"{}", action=action)

    writes.freeze_for_transfer(AGENT)
    with pytest.raises(AgentFrozenError):
        _ = writes.update_publication_read_state(AGENT, request, body, action=action)
    away = signed_handoff(origin, "laptop-air")
    writes.observe(AGENT, (origin, away))
    snapshot_trust, placement, links = writes.read_route_snapshot(AGENT)
    assert snapshot_trust.revision == trust.revision
    assert placement.owner_node == "laptop-air"
    assert links == (origin, away)
    with pytest.raises(NotCurrentOwnerError):
        _ = writes.update_publication_read_state(AGENT, request, body, action=action)

    back = signed_handoff(away, "mini")
    writes.activate(AGENT, (origin, away, back))
    with pytest.raises(StaleOwnerRouteError):
        _ = writes.update_publication_read_state(AGENT, request, body, action=action)
    renewed = _request(trust, action, body, generation=2)
    assert writes.update_publication_read_state(AGENT, renewed, body, action=action) == first
    with write_transaction(tmp_path / str(AGENT) / "agent.db", darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (1,)


def test_advance_seen_resolves_the_real_publication_limit(tmp_path: Path) -> None:
    writes, trust = _host(tmp_path)
    writes.activate(AGENT, (signed_origin("mini"),))
    action = ReadStateAction.ADVANCE_SEEN
    body = canonical_read_state_body(action, up_to_id=1)
    request = _request(trust, action, body)
    with pytest.raises(ValueError):
        _ = writes.update_publication_read_state(AGENT, request, body, action=action)
    with write_transaction(tmp_path / str(AGENT) / "agent.db", darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (0,)
        _ = append_publication_content(
            conn,
            "test-publication",
            "new content",
            mode="sdk",
            suggestions=(),
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
        )
    assert writes.update_publication_read_state(AGENT, request, body, action=action).seen_id == 1


def test_owner_ack_is_signed_after_commit_and_settles_only_the_bound_attempt(
    tmp_path: Path,
) -> None:
    ingress, trust = _host(tmp_path / "ingress", node_id="laptop-air")
    owner, _ = _host(tmp_path / "owner")
    origin = signed_origin()
    ingress.observe(AGENT, (origin,))
    owner.activate(AGENT, (origin,))
    action = ReadStateAction.MARK
    body = canonical_read_state_body(action)
    request = _request(trust, action, body)
    proof = verify_user_origin(
        trust, request, local_node="mini", target_agent=AGENT, action=action, body=body
    )
    queued = ingress.enqueue_publication_read_state(proof)
    attempt = ingress.record_publication_read_attempt(queued.queue_id, proof)
    read_database = tmp_path / "owner" / str(AGENT) / "agent.db"

    def sign_after_readback(payload: bytes) -> bytes:
        with write_transaction(read_database, darwin=False, timeout_s=0) as conn:
            assert conn.execute(
                "SELECT seen_id, manual_unread_revision FROM publication_read_receipts"
            ).fetchone() == (0, 1)
        return KEYS["mini"].sign(payload)

    ack, result = owner.commit_publication_read_delivery(
        AGENT, request, body, action=action, sign=sign_after_readback
    )
    with pytest.raises(InvalidSignatureError):
        _ = ingress.settle_publication_read_attempt(attempt, ack, b"{}")
    forged = replace(ack, signature=KEYS["laptop-air"].sign(ack.signing_bytes()))
    with pytest.raises(InvalidSignatureError):
        _ = ingress.settle_publication_read_attempt(attempt, forged, result)

    invalid = b'{"state":"applied","seen_id":-1,"manual_unread_revision":"1"}'
    malformed = sign_publication_read_ack(proof, invalid, sign=KEYS["mini"].sign)
    with pytest.raises(PublicationOutboxAttemptError, match="not canonical"):
        _ = ingress.settle_publication_read_attempt(attempt, malformed, invalid)

    assert [item.receipt for item in ingress.pending_publication_read_state(limit=10)] == [queued]
    reopened = replace(ingress, node=replace(ingress.node, commit_gate=Lock()))
    assert reopened.settle_publication_read_attempt(attempt, ack, result)
    assert reopened.settle_publication_read_attempt(attempt, ack, result)
    assert reopened.pending_publication_read_state(limit=10) == []
    assert reopened.enqueue_publication_read_state(proof) == queued


def test_owner_commit_failure_never_signs_an_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, trust = _host(tmp_path)
    owner.activate(AGENT, (signed_origin(),))
    action = ReadStateAction.MARK
    body = canonical_read_state_body(action)
    request = _request(trust, action, body)
    target_db = tmp_path / str(AGENT) / "agent.db"

    @contextmanager
    def deny_target_commit(
        _owner: OwnerLocalWrites, database: Path
    ) -> Generator[sqlite3.Connection]:
        with write_transaction(database, darwin=False, timeout_s=0) as conn:
            yield conn
            if database == target_db:
                conn.set_authorizer(
                    lambda code, first, _arg, _source, _trigger: (
                        sqlite3.SQLITE_DENY
                        if code == sqlite3.SQLITE_TRANSACTION and first == "COMMIT"
                        else sqlite3.SQLITE_OK
                    )
                )

    with monkeypatch.context() as patch:
        patch.setattr(OwnerLocalWrites, "_transaction", deny_target_commit)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _ = owner.commit_publication_read_delivery(
                AGENT,
                request,
                body,
                action=action,
                sign=lambda _payload: pytest.fail("COMMIT failed before signing"),
            )
    with write_transaction(target_db, darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (0,)


@pytest.mark.parametrize(
    ("failure", "queued_count", "receipt_count"),
    [
        ("enqueue", 0, 0),
        ("owner", 1, 0),
        ("settle", 1, 1),
    ],
)
def test_local_intent_commit_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    queued_count: int,
    receipt_count: int,
) -> None:
    writes, trust = _host(tmp_path)
    writes.activate(AGENT, (signed_origin(),))
    action = ReadStateAction.MARK
    body = canonical_read_state_body(action)
    request = _request(trust, action, body, ingress="mini")
    proof = verify_user_origin(
        trust,
        request,
        local_node="mini",
        target_agent=AGENT,
        action=action,
        body=body,
    )
    target_db = tmp_path / str(AGENT) / "agent.db"
    node_db = writes.node.node_database
    node_transactions = 0

    @contextmanager
    def fail_commit(_owner: OwnerLocalWrites, database: Path) -> Generator[sqlite3.Connection]:
        nonlocal node_transactions
        if database == node_db:
            node_transactions += 1
        with write_transaction(database, darwin=False, timeout_s=0) as conn:
            yield conn
            deny = (failure == "owner" and database == target_db) or (
                database == node_db
                and (failure, node_transactions) in {("enqueue", 2), ("settle", 3)}
            )
            if deny:
                conn.set_authorizer(
                    lambda code, first, _arg, _source, _trigger: (
                        sqlite3.SQLITE_DENY
                        if code == sqlite3.SQLITE_TRANSACTION and first == "COMMIT"
                        else sqlite3.SQLITE_OK
                    )
                )

    with monkeypatch.context() as patch:
        patch.setattr(OwnerLocalWrites, "_transaction", fail_commit)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _ = writes.apply_local_publication_read_state(proof, sign=KEYS["mini"].sign)

    reopened = replace(writes, node=replace(writes.node, commit_gate=Lock()))
    pending = reopened.pending_publication_read_state(limit=10)
    assert len(pending) == queued_count
    with write_transaction(target_db, darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT COUNT(*) FROM publication_read_receipts").fetchone() == (
            receipt_count,
        )
    if pending:
        attempt = reopened.record_publication_read_attempt(pending[0].receipt.queue_id, proof)
        ack, result = reopened.commit_publication_read_delivery(
            AGENT, request, body, action=action, sign=KEYS["mini"].sign
        )
        assert reopened.settle_publication_read_attempt(attempt, ack, result)
    applied = reopened.apply_local_publication_read_state(proof, sign=KEYS["mini"].sign)
    assert isinstance(applied, PublicationReadState)
    assert applied.manual_unread_revision == 1
    assert reopened.pending_publication_read_state(limit=10) == []
