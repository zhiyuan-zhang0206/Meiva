import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import (
    NotCurrentOwnerError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    UnprovenFutureRouteError,
)
from base.agents.to_user.delivery.read_state import (
    MarkManualUnread,
    apply_read_state,
    import_seen_position,
)
from base.agents.to_user.delivery.sqlite_store import (
    append_publication_content,
    ensure_publication_schema,
    latest_publication_id,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.publication_feed import (
    PublicationFeedGrant,
    PublicationFeedQuery,
    PublicationFeedRequest,
    PublicationFeedScopeError,
)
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
from base.cluster.authority.peer_contract.trust import InvalidSignatureError, body_digest
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"reading publications must not wake {agent}")


def _request(grant: PublicationFeedGrant, query: bytes, generation: int) -> PublicationFeedRequest:
    request = PublicationFeedRequest(
        grant, "mini", "cluster", "administrator", AGENT, generation, body_digest(query), b""
    )
    return replace(request, signature=KEYS["laptop-air"].sign(request.signing_bytes()))


def test_publication_feed_checks_peer_and_owner_and_reads_pending_from_one_snapshot(
    tmp_path: Path,
) -> None:
    (tmp_path / str(AGENT)).mkdir()
    genesis = signed_membership()
    trust = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = OwnerLocalNode(tmp_path, tmp_path / "node.db", log, "mini", False, 0, Lock())
    writer = OwnerLocalWrites(node, lambda _principal, _target: False, _Wake())
    writer.append_membership(genesis)
    origin = signed_origin()
    writer.activate(AGENT, (origin,))
    with write_transaction(tmp_path / str(AGENT) / "agent.db", darwin=False, timeout_s=0) as conn:
        ensure_publication_schema(conn)
        for key in ("first", "second", "third"):
            _ = append_publication_content(
                conn, key, key, mode="sdk", created_at=datetime(2026, 12, 13, tzinfo=UTC)
            )
        import_seen_position(conn, seen_id=2, latest_delivery_id=latest_publication_id)
        _ = apply_read_state(
            conn,
            MarkManualUnread(),
            principal="cluster:administrator",
            operation_key="mark",
            latest_delivery_id=latest_publication_id,
        )
    principal = OriginPrincipal("cluster:administrator")
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = writer.read_roster_publication_attention(AGENT, 0, principal=principal)

    def authorize_attention(subject: OriginPrincipal, target: UUID) -> bool:
        return subject == principal and target == AGENT

    writer = replace(writer, admit_attention=authorize_attention)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = writer.read_roster_publication_attention(
            AGENT, 0, principal=OriginPrincipal("cluster:another")
        )
    attention = writer.read_roster_publication_attention(AGENT, 0, principal=principal)
    assert attention.has_unread_user_messages and attention.manual_unread_revision == "1"
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.read_roster_publication_attention(AGENT, 1, principal=principal)
    unsigned = PublicationFeedGrant(
        CLUSTER, "laptop-air", trust.revision.version, trust.revision.digest, b""
    )
    grant = replace(unsigned, signature=KEYS["operator"].sign(unsigned.signing_bytes()))
    query = PublicationFeedQuery(True, 0, 1, True).canonical_bytes()
    request = _request(grant, query, generation=0)
    page = writer.read_publication_page(AGENT, request, query, authenticated_ingress_node="laptop-air")
    assert page.seen_id == 2
    assert [item.id for item in page.items] == [3]

    with pytest.raises(PublicationFeedScopeError):
        _ = writer.read_publication_page(AGENT, request, query, authenticated_ingress_node=None)
    with pytest.raises(PublicationFeedScopeError):
        _ = writer.read_publication_page(AGENT, request, query, authenticated_ingress_node="air")
    with pytest.raises(InvalidSignatureError):
        _ = writer.read_publication_page(
            AGENT,
            request,
            PublicationFeedQuery(False, 0, 1, True).canonical_bytes(),
            authenticated_ingress_node="laptop-air",
        )
    with pytest.raises(UnprovenFutureRouteError):
        _ = writer.read_publication_page(
            AGENT, _request(grant, query, generation=1), query, authenticated_ingress_node="laptop-air"
        )
    writer.freeze_for_transfer(AGENT)
    writer.observe(AGENT, (origin, signed_handoff(origin, "air")))
    with pytest.raises(NotCurrentOwnerError):
        _ = writer.read_publication_page(AGENT, request, query, authenticated_ingress_node="laptop-air")
    with pytest.raises(NotCurrentOwnerError):
        _ = writer.read_roster_publication_attention(AGENT, 0, principal=principal)
