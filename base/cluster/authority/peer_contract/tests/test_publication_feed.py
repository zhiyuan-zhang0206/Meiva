from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.publication_feed import (
    PublicationFeedGrant,
    PublicationFeedQuery,
    PublicationFeedRequest,
    PublicationFeedScopeError,
    VerifiedPublicationFeedRead,
    verify_publication_feed_request,
)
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
    InvalidSignatureError,
    RevokedNodeError,
    StaleMembershipError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    ReadStateAction,
    UserOriginRequest,
    canonical_read_state_body,
    verify_user_origin,
)
from base.cluster.authority.peer_contract.wire import (
    PeerWireError,
    decode_publication_feed_request,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.host.boundary.untyped import object_of

_INGRESS = "laptop-air"
_OWNER = "mini"
_QUERY = PublicationFeedQuery(pending=True, after_id=0, limit=100, newest=False)


def _grant(trust: ClusterTrust, *, signer: str = "operator") -> PublicationFeedGrant:
    unsigned = PublicationFeedGrant(
        CLUSTER, _INGRESS, trust.revision.version, trust.revision.digest, b""
    )
    return replace(unsigned, signature=KEYS[signer].sign(unsigned.signing_bytes()))


def _request(grant: PublicationFeedGrant, query_body: bytes) -> PublicationFeedRequest:
    unsigned = PublicationFeedRequest(
        grant, _OWNER, "cluster", "administrator", AGENT, 0, body_digest(query_body), b""
    )
    return replace(unsigned, signature=KEYS[_INGRESS].sign(unsigned.signing_bytes()))


def _verify(
    trust: ClusterTrust,
    request: PublicationFeedRequest,
    query_body: bytes,
    *,
    ingress_node: str | None = _INGRESS,
) -> VerifiedPublicationFeedRead:
    return verify_publication_feed_request(
        trust,
        request,
        query_body,
        local_node=_OWNER,
        target_agent=AGENT,
        authenticated_ingress_node=ingress_node,
    )


@pytest.mark.parametrize("query", [_QUERY, PublicationFeedQuery(False, MAX_SEQ, 200, True)])
def test_operator_grant_and_ingress_request_round_trip(query: PublicationFeedQuery) -> None:
    trust = verify_document(signed_membership())
    grant = _grant(trust)
    query_body = query.canonical_bytes()
    request = _request(grant, query_body)
    decoded = decode_publication_feed_request(
        request.signing_bytes(),
        request.signature,
        grant_payload=grant.signing_bytes(),
        grant_signature=grant.signature,
    )
    proof = _verify(trust, decoded, query_body)
    assert proof.request == request and proof.query == query
    assert proof.principal == "cluster:administrator"


@pytest.mark.parametrize("peer", [None, "", "air"])
def test_captured_request_needs_the_independently_authenticated_ingress(peer: str | None) -> None:
    trust = verify_document(signed_membership())
    query = _QUERY.canonical_bytes()
    request = _request(_grant(trust), query)
    with pytest.raises(PublicationFeedScopeError, match="authenticated peer"):
        _ = _verify(trust, request, query, ingress_node=peer)


def test_active_writer_cannot_issue_read_grants_or_substitute_a_write_proof() -> None:
    trust = verify_document(signed_membership(user_read_state_ingress=frozenset({_INGRESS})))
    query = _QUERY.canonical_bytes()
    with pytest.raises(InvalidSignatureError):
        _ = _verify(trust, _request(_grant(trust, signer=_INGRESS), query), query)
    action = ReadStateAction.MARK
    body = canonical_read_state_body(action)
    write = UserOriginRequest(
        CLUSTER,
        _INGRESS,
        _OWNER,
        "cluster",
        "administrator",
        AGENT,
        0,
        action,
        "write-operation",
        body_digest(body),
        trust.revision.version,
        trust.revision.digest,
        b"",
    )
    write = replace(write, signature=KEYS[_INGRESS].sign(write.signing_bytes()))
    _ = verify_user_origin(
        trust, write, local_node=_OWNER, target_agent=AGENT, action=action, body=body
    )
    with pytest.raises(PublicationFeedScopeError, match="signed publication feed proof"):
        _ = _verify(trust, cast(PublicationFeedRequest, write), query)


def test_feed_proof_binds_query_target_and_receiver() -> None:
    trust = verify_document(signed_membership())
    query = _QUERY.canonical_bytes()
    request = _request(_grant(trust), query)
    with pytest.raises(InvalidSignatureError, match="query"):
        _ = _verify(trust, request, replace(_QUERY, after_id=1).canonical_bytes())
    for owner, agent in [("air", AGENT), (_OWNER, OTHER_AGENT)]:
        with pytest.raises(PublicationFeedScopeError, match="another node or agent"):
            _ = verify_publication_feed_request(
                trust,
                request,
                query,
                local_node=owner,
                target_agent=agent,
                authenticated_ingress_node=_INGRESS,
            )


@pytest.mark.parametrize(
    "query",
    [
        b'{"after_id":0,"limit":100,"newest":false,"pending":1}',
        b'{"after_id":true,"limit":100,"newest":false,"pending":true}',
        b'{"after_id":9223372036854775808,"limit":100,"newest":false,"pending":true}',
        b'{"after_id":-1,"limit":100,"newest":false,"pending":true}',
        b'{"after_id":0,"limit":0,"newest":false,"pending":true}',
        b'{"after_id":0,"limit":201,"newest":false,"pending":true}',
        b'{"after_id":0,"limit":100,"limit":100,"newest":false,"pending":true}',
        b'{"after_id":0,"limit":100,"newest":false}',
        b'{"after_id":0,"limit":100,"newest":false,"pending":true,"other":0}',
    ],
)
def test_even_signed_noncanonical_queries_are_rejected(query: bytes) -> None:
    trust = verify_document(signed_membership())
    with pytest.raises(PublicationFeedScopeError):
        _ = _verify(trust, _request(_grant(trust), query), query)


def test_feed_wire_rejects_a_different_grant_and_noncanonical_headers() -> None:
    trust = verify_document(signed_membership())
    grant = _grant(trust)
    request = _request(grant, _QUERY.canonical_bytes())
    with pytest.raises(PeerWireError):
        _ = decode_publication_feed_request(
            request.signing_bytes(),
            request.signature,
            grant_payload=replace(grant, ingress_node="air").signing_bytes(),
            grant_signature=grant.signature,
        )
    with pytest.raises(PeerWireError):
        _ = decode_publication_feed_request(
            request.signing_bytes(),
            request.signature,
            grant_payload=grant.signing_bytes().replace(b'"action":', b'"action": '),
            grant_signature=grant.signature,
        )
    with pytest.raises(PeerWireError):
        _ = decode_publication_feed_request(
            request.signing_bytes().replace(b'"routed_generation":0', b'"routed_generation":true'),
            request.signature,
            grant_payload=grant.signing_bytes(),
            grant_signature=grant.signature,
        )


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)
def test_existing_membership_reopens_and_governs_grant_replay_and_revocation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "node.db"
    genesis = signed_membership(user_read_state_ingress=frozenset({_INGRESS}))
    v1 = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), v1.revision.digest)
    old_query = _QUERY.canonical_bytes()
    old = _request(_grant(v1), old_query)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        log.create_schema(conn)
        log.append(conn, genesis)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        committed = log.read(conn)
        assert committed is not None and committed.revision == v1.revision
        assert _verify(committed, old, old_query).query == _QUERY
        log.append(conn, signed_membership(version=2, previous=committed.revision))
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        current = log.read(conn)
        assert current is not None and current.revision.version == 2
        with pytest.raises(StaleMembershipError):
            _ = _verify(current, old, old_query)
        current_request = _request(_grant(current), old_query)
        assert _verify(current, current_request, old_query).query == _QUERY
        log.append(
            conn,
            signed_membership(version=3, previous=current.revision, revoked=frozenset({_INGRESS})),
        )
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        revoked = log.read(conn)
        assert revoked is not None and revoked.revision.version == 3
        with pytest.raises(StaleMembershipError):
            _ = _verify(revoked, current_request, old_query)
        with pytest.raises(RevokedNodeError):
            _ = _verify(revoked, _request(_grant(revoked), old_query), old_query)
        row = object_of(
            conn.execute("SELECT payload, signature FROM membership_log WHERE version = 1").fetchone
        )
        assert row == (genesis.signing_bytes(), genesis.signature)
