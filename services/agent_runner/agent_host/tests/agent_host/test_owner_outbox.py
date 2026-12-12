import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    UserIngressNotAuthorizedError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    canonical_read_state_body,
    verify_user_origin,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_outbox import PublicationOutboxConflictError

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"outbox enqueue must not wake the target {agent}")


def _writer(path: Path) -> tuple[OwnerLocalWrites, ClusterTrust]:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mba", "air"}))
    trust = verify_document(genesis)
    membership = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = OwnerLocalNode(
        path, path / "node.db", membership, "mba", darwin=False, timeout_s=0, commit_gate=Lock()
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
    ingress: str = "mba",
) -> AuthorizedUserOrigin:
    action = ReadStateAction.ADVANCE_SEEN
    body = canonical_read_state_body(action, up_to_id=cursor)
    request = UserOriginRequest(
        cluster_id=CLUSTER,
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
    assert reprovisioned.pending_publication_read_state(limit=10) == []
    second = reprovisioned.enqueue_publication_read_state(_proof(trust, ingress="air"))
    assert second.queue_id != first.queue_id
    assert [pending.receipt for pending in writes.pending_publication_read_state(limit=10)] == [
        first
    ]
