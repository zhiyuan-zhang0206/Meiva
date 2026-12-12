import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    UserIngressNotAuthorizedError,
    body_digest,
    verify_membership,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    canonical_read_state_body,
    verify_user_origin,
)
from base.daemon.health import RouteHandler
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_outbox import (
    PublicationOutboxAttemptError,
    PublicationOutboxConflictError,
    PublicationOutboxScopeError,
    settle_attempt,
)
from services.agent_runner.agent_host.lifecycle.instance import take_instance_lock

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"outbox enqueue must not wake the target {agent}")


def _writer(path: Path) -> tuple[OwnerLocalWrites, ClusterTrust]:
    genesis = signed_membership(user_read_state_ingress=frozenset({"laptop-air", "air"}))
    trust = verify_document(genesis)
    membership = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = OwnerLocalNode(
        path, path / "node.db", membership, "laptop-air", darwin=False, timeout_s=0, commit_gate=Lock()
    )
    writes = OwnerLocalWrites(node, lambda _principal, _target: False, _Wake())
    writes.append_membership(genesis)
    return writes, trust


def _proof(
    trust: ClusterTrust,
    *,
    target: UUID = AGENT,
    audience: str = "mini",
    generation: int = 0,
    cursor: int = 2,
    ingress: str = "laptop-air",
) -> AuthorizedUserOrigin:
    action = ReadStateAction.ADVANCE_SEEN
    body = canonical_read_state_body(action, up_to_id=cursor)
    request = UserOriginRequest(
        cluster_id=trust.cluster_id,
        ingress_node=ingress,
        audience_node=audience,
        principal_kind="cluster",
        principal_subject="administrator",
        target_agent=target,
        routed_generation=generation,
        action=action,
        operation_key="unread-once",
        body_digest=body_digest(body),
        membership_version=trust.revision.version,
        membership_digest=trust.revision.digest,
        signature=b"",
    )
    signed = replace(request, signature=KEYS[ingress].sign(request.signing_bytes()))
    return verify_user_origin(
        trust, signed, local_node=audience, target_agent=target, action=action, body=body
    )


def test_outbox_reopen_and_reroute_preserve_the_business_command(tmp_path: Path) -> None:
    writes, trust = _writer(tmp_path)
    proof = _proof(trust)
    first = writes.enqueue_publication_read_state(proof)
    reopened = replace(writes, node=replace(writes.node, commit_gate=Lock()))
    assert (
        reopened.enqueue_publication_read_state(_proof(trust, audience="air", generation=4))
        == first
    )
    with pytest.raises(PublicationOutboxConflictError):
        _ = reopened.enqueue_publication_read_state(_proof(trust, target=OTHER_AGENT))
    with pytest.raises(PublicationOutboxConflictError):
        _ = reopened.enqueue_publication_read_state(_proof(trust, cursor=3))
    (pending,) = reopened.pending_publication_read_state(limit=10)
    assert (pending.receipt, pending.principal, pending.body) == (
        first,
        proof.principal,
        proof.body,
    )
    assert reopened.pending_publication_read_state(after_id=first.queue_id, limit=10) == []


def test_current_local_ingress_precedes_the_receipt(tmp_path: Path) -> None:
    writes, trust = _writer(tmp_path)
    proof = _proof(trust)
    _ = writes.enqueue_publication_read_state(proof)
    with pytest.raises(UserOriginScopeError):
        _ = writes.enqueue_publication_read_state(_proof(trust, ingress="air"))
    writes.append_membership(signed_membership(version=2, previous=trust.revision))
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = writes.enqueue_publication_read_state(proof)
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = writes.pending_publication_read_state(limit=10)


def test_failed_commit_never_returns_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes, trust = _writer(tmp_path)
    proof = _proof(trust)

    @contextmanager
    def deny_commit(_writer: OwnerLocalWrites, database: Path) -> Generator[sqlite3.Connection]:
        with write_transaction(database, darwin=False, timeout_s=0) as conn:
            yield conn
            conn.set_authorizer(
                lambda action, arg, _detail, _database, _trigger: (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT"
                    else sqlite3.SQLITE_OK
                )
            )

    with monkeypatch.context() as patch:
        patch.setattr(OwnerLocalWrites, "_transaction", deny_commit)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _ = writes.enqueue_publication_read_state(proof)
    assert writes.pending_publication_read_state(limit=10) == []
    delivered_to_queue = writes.enqueue_publication_read_state(proof)
    assert writes.pending_publication_read_state(limit=10)[0].receipt == delivered_to_queue


def test_existing_queue_cannot_be_resigned_after_reprovisioning(tmp_path: Path) -> None:
    writes, trust = _writer(tmp_path)
    first = writes.enqueue_publication_read_state(_proof(trust))
    reprovisioned = replace(writes, node=replace(writes.node, local_node="air"))
    with pytest.raises(PublicationOutboxScopeError):
        _ = reprovisioned.pending_publication_read_state(limit=10)
    with pytest.raises(PublicationOutboxScopeError):
        _ = reprovisioned.enqueue_publication_read_state(_proof(trust, ingress="air"))

    cluster = "another-cluster"
    genesis = signed_membership(cluster=cluster, user_read_state_ingress=frozenset({"laptop-air"}))
    operator = public_key(KEYS["operator"])
    other_trust = verify_membership(
        cluster_id=cluster,
        operator_key=operator,
        document=genesis,
        held=None,
        verify=verify_ed25519,
    )
    log = MembershipLog(cluster, operator, other_trust.revision.digest)
    other_cluster = replace(writes, node=replace(writes.node, membership=log))
    other_cluster.append_membership(genesis)
    with pytest.raises(PublicationOutboxScopeError):
        _ = other_cluster.pending_publication_read_state(limit=10)
    with pytest.raises(PublicationOutboxScopeError):
        _ = other_cluster.enqueue_publication_read_state(_proof(other_trust))

    assert [pending.receipt for pending in writes.pending_publication_read_state(limit=10)] == [
        first
    ]


@pytest.mark.parametrize(
    ("after_id", "limit"), [(2**63, 1), (0, 2**63), (-1, 1), (0, 0), (0, True)]
)
def test_pending_page_rejects_values_outside_the_sqlite_integer_range(
    tmp_path: Path, after_id: int, limit: int
) -> None:
    writes, _ = _writer(tmp_path)
    with pytest.raises(ValueError, match="invalid read-state outbox page"):
        _ = writes.pending_publication_read_state(after_id=after_id, limit=limit)


@pytest.mark.parametrize("missing_table", [False, True], ids=["missing-row", "missing-table"])
def test_nonempty_outbox_cannot_be_rebound_after_losing_scope(
    tmp_path: Path, missing_table: bool
) -> None:
    writes, trust = _writer(tmp_path)
    receipt = writes.enqueue_publication_read_state(_proof(trust))
    database = writes.node.node_database
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        if missing_table:
            _ = conn.execute("DROP TABLE publication_read_outbox_scope")
        else:
            _ = conn.execute("DELETE FROM publication_read_outbox_scope")

    replacement = replace(writes, node=replace(writes.node, local_node="air", commit_gate=Lock()))
    error = "nonempty node outbox has no enrollment binding"
    with pytest.raises(PublicationOutboxScopeError, match=error):
        _ = replacement.pending_publication_read_state(after_id=receipt.queue_id, limit=10)
    with pytest.raises(PublicationOutboxScopeError, match=error):
        _ = replacement.enqueue_publication_read_state(_proof(trust, ingress="air"))
    with pytest.raises(PublicationOutboxScopeError, match=error):
        _ = writes.enqueue_publication_read_state(_proof(trust))

    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert conn.execute("SELECT id FROM publication_read_outbox").fetchall() == [
            (receipt.queue_id,)
        ]
        assert conn.execute(
            "SELECT name FROM sqlite_schema WHERE name = 'publication_read_outbox_scope'"
        ).fetchone() == (None if missing_table else ("publication_read_outbox_scope",))
        if not missing_table:
            assert conn.execute(
                "SELECT COUNT(*) FROM publication_read_outbox_scope"
            ).fetchone() == (0,)


def test_empty_outbox_binds_once_and_reopens_in_the_same_scope(tmp_path: Path) -> None:
    writes, trust = _writer(tmp_path)
    assert writes.pending_publication_read_state(limit=10) == []
    reopened = replace(writes, node=replace(writes.node, commit_gate=Lock()))
    assert reopened.pending_publication_read_state(limit=10) == []
    replacement = replace(reopened, node=replace(reopened.node, local_node="air"))
    with pytest.raises(PublicationOutboxScopeError, match="different enrollment"):
        _ = replacement.pending_publication_read_state(limit=10)
    receipt = reopened.enqueue_publication_read_state(_proof(trust))
    assert [row.receipt for row in writes.pending_publication_read_state(limit=10)] == [receipt]


def test_mounted_outbox_restarts_and_checks_committed_membership(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"laptop-air"}))
    trust = verify_document(genesis)
    membership = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    mounts: list[OwnerLocalWrites] = []

    def bind_routes(writes: OwnerLocalWrites) -> dict[tuple[str, str], RouteHandler]:
        mounts.append(writes)
        return {}

    boot = OwnerLocalBoot(
        membership,
        timeout_s=0,
        admit_inbound=lambda _principal, _target: False,
        waker=_Wake(),
        bind_routes=bind_routes,
    )
    first = take_instance_lock(tmp_path)
    try:
        _ = boot.mount(first, local_node="laptop-air", darwin=False)
        (writer,) = mounts
        writer.append_membership(genesis)
        receipt = writer.enqueue_publication_read_state(_proof(trust))
    finally:
        first.close()

    second = take_instance_lock(tmp_path)
    try:
        _ = boot.mount(second, local_node="laptop-air", darwin=False)
        restarted = mounts[-1]
        assert restarted.node.node_database == second.home / "state" / "node.db"
        assert restarted.enqueue_publication_read_state(_proof(trust, audience="air")) == receipt
        assert [item.receipt for item in restarted.pending_publication_read_state(limit=10)] == [
            receipt
        ]
        restarted.append_membership(signed_membership(version=2, previous=trust.revision))
        with pytest.raises(UserIngressNotAuthorizedError):
            _ = restarted.enqueue_publication_read_state(_proof(trust))
    finally:
        second.close()


def test_outbox_attempt_pins_the_route_and_the_queued_command(tmp_path: Path) -> None:
    writes, trust = _writer(tmp_path)
    (tmp_path / str(AGENT)).mkdir()
    origin = signed_origin("mini")
    writes.observe(AGENT, (origin,))
    proof = _proof(trust)
    receipt = writes.enqueue_publication_read_state(proof)
    first = writes.record_publication_read_attempt(receipt.queue_id, proof)
    assert (first.target_agent, first.owner_node, first.owner_generation) == (AGENT, "mini", 0)
    assert first.request_digest == body_digest(
        proof.request.signing_bytes() + proof.request.signature
    )
    with pytest.raises(PublicationOutboxAttemptError, match="queued command"):
        _ = writes.record_publication_read_attempt(receipt.queue_id, _proof(trust, cursor=3))
    with pytest.raises(PublicationOutboxAttemptError, match="current route"):
        _ = writes.record_publication_read_attempt(receipt.queue_id, _proof(trust, audience="air"))

    writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
    newer_proof = _proof(trust, audience="air", generation=1)
    reopened = replace(writes, node=replace(writes.node, commit_gate=Lock()))
    second = reopened.record_publication_read_attempt(receipt.queue_id, newer_proof)
    assert second.owner_generation == 1 and second.request_digest != first.request_digest

    with write_transaction(writes.node.node_database, darwin=False, timeout_s=0) as conn:
        assert not settle_attempt(
            conn, first, cluster_id=CLUSTER, ingress_node="laptop-air", verified_ack_digest="old-receipt"
        )
    assert [item.receipt for item in reopened.pending_publication_read_state(limit=10)] == [receipt]
    with write_transaction(writes.node.node_database, darwin=False, timeout_s=0) as conn:
        assert settle_attempt(
            conn, second, cluster_id=CLUSTER, ingress_node="laptop-air", verified_ack_digest="new-receipt"
        )
        assert settle_attempt(
            conn, second, cluster_id=CLUSTER, ingress_node="laptop-air", verified_ack_digest="new-receipt"
        )
        assert not settle_attempt(
            conn,
            second,
            cluster_id=CLUSTER,
            ingress_node="laptop-air",
            verified_ack_digest="other-receipt",
        )
    assert reopened.pending_publication_read_state(limit=10) == []
    assert reopened.enqueue_publication_read_state(newer_proof) == receipt
    with pytest.raises(PublicationOutboxAttemptError, match="already confirmed"):
        _ = reopened.record_publication_read_attempt(receipt.queue_id, newer_proof)
