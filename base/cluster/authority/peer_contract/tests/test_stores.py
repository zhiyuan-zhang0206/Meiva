from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
    authorize_agent_origin,
    authorize_agent_request,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    EMPTY,
    KEYS,
    OTHER_AGENT,
    authenticated_request,
    cluster_trust,
    public_key,
    signed_handoff,
    signed_link,
    signed_membership,
    signed_origin,
    signed_request,
    verified_placement,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    InvalidSignatureError,
    MembershipGapError,
    PeerContractError,
    RevokedNodeError,
    StaleMembershipError,
    body_digest,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction

_TEST_SQLITE = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


def _deny_commit(action: int, operation: str | None, *_args: str | None) -> int:
    if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@_TEST_SQLITE
def test_membership_log_recovers_only_signed_committed_history(tmp_path: Path) -> None:
    def write():
        return write_transaction(tmp_path / "node.db", darwin=False, timeout_s=0)

    genesis = signed_membership()
    held = verify_document(genesis).revision
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), held.digest)
    other_genesis = signed_membership(revoked=frozenset({"mba"}))
    revoked = signed_membership(version=2, previous=held, revoked=frozenset({"mba"}))
    with write() as conn:
        log.create_schema(conn)
        with pytest.raises(PeerContractError, match="pinned digest"):
            log.append(conn, other_genesis)
        log.append(conn, genesis)
    with pytest.raises(sqlite3.DatabaseError), write() as conn:
        log.append(conn, revoked)
        conn.set_authorizer(_deny_commit)
    with write() as conn:
        loaded = log.read(conn)
        assert loaded is not None and loaded.revision == held
        future = signed_membership(version=3, previous=verify_document(revoked, held=held).revision)
        with pytest.raises(MembershipGapError):
            log.append(conn, future)
        log.append(conn, revoked)
        log.append(conn, revoked)
    with write() as conn:
        loaded = log.read(conn)
        assert (
            loaded is not None and loaded.revision == verify_document(revoked, held=held).revision
        )
        with pytest.raises(RevokedNodeError):
            log.append(conn, future)


@_TEST_SQLITE
def test_agent_authority_persists_scope_freeze_and_handoff_atomically(tmp_path: Path) -> None:
    def write():
        return write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=0)

    store = AgentAuthorityStore(CLUSTER, AGENT)
    trust = cluster_trust()
    origin = signed_origin()
    next_owner = signed_handoff(origin, "air")
    with write() as conn:
        store.create_schema(conn)
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT).read(conn)
    with pytest.raises(sqlite3.DatabaseError), write() as conn:
        store.activate(conn, trust=trust, local_node="mini", chain=(origin,))
        conn.set_authorizer(_deny_commit)
    with write() as conn:
        assert store.read(conn) == AuthorityState(EMPTY)
        store.activate(conn, trust=trust, local_node="mini", chain=(origin,))
        assert store.read(conn).writable
        store.freeze_for_transfer(conn)
    with pytest.raises(sqlite3.DatabaseError), write() as conn:
        store.observe(conn, trust=trust, chain=(origin, next_owner))
        conn.set_authorizer(_deny_commit)
    with write() as conn:
        assert store.read(conn) == AuthorityState(
            verified_placement(origin), AuthorityStatus.FROZEN
        )
        store.observe(conn, trust=trust, chain=(origin, next_owner))
    with write() as conn:
        state = store.read(conn)
        assert state == AuthorityState(
            verified_placement(origin, next_owner), AuthorityStatus.RELINQUISHED
        )
        with pytest.raises(PeerContractError, match="requires active"):
            store.freeze_for_transfer(conn)
        assert store.read(conn) == state
        _ = conn.execute("UPDATE owner_authority SET status = 'invalid'")
        with pytest.raises(ValueError, match="invalid"):
            _ = store.read(conn)


@_TEST_SQLITE
def test_consumer_uses_committed_membership_and_the_route_bound_body(tmp_path: Path) -> None:
    def write(name: str):
        return write_transaction(tmp_path / name, darwin=False, timeout_s=0)

    genesis = signed_membership()
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), body_digest(genesis.signing_bytes()))
    with write("node.db") as conn:
        log.create_schema(conn)
        log.append(conn, genesis)
    with write("node.db") as conn:
        trust = log.read(conn)
    assert trust is not None
    held = verified_placement(signed_origin("mba"))
    store = AgentAuthorityStore(CLUSTER, OTHER_AGENT)
    destination = signed_link(
        index=0,
        agent=OTHER_AGENT,
        owner="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
    )
    body = b'{"message":"hello"}'
    signed = signed_request(body=body)
    with write("agent.db") as conn:
        store.create_schema(conn)
        store.activate(conn, trust=trust, local_node="mini", chain=(destination,))
        _ = conn.execute("CREATE TABLE received (principal TEXT, body BLOB)")

    def receive(action: str, request_body: bytes) -> None:
        with write("node.db") as conn:
            current = log.read(conn)
        assert current is not None
        with write("agent.db") as conn:
            assert store.read(conn).writable
            proof = authorize_agent_request(
                current, signed, local_node="mini", action=action, body=request_body, held=held
            )
            _ = conn.execute(
                "INSERT INTO received VALUES (?, ?)", (proof.principal, proof.peer.body)
            )

    with pytest.raises(InvalidSignatureError):
        receive("inbox.accept", b"{}")
    with pytest.raises(PeerContractError, match="another node or action"):
        receive("inbox.lookup", body)
    receive("inbox.accept", body)
    old_peer = authenticated_request(signed_request(), trust=trust)
    revoked = signed_membership(version=2, previous=trust.revision, revoked=frozenset({"mba"}))
    with write("node.db") as conn:
        log.append(conn, revoked)
    with write("node.db") as conn:
        current = log.read(conn)
    assert current is not None
    with pytest.raises(StaleMembershipError):
        _ = authorize_agent_origin(current, old_peer, local_node="mini", held=held)
    with pytest.raises(RevokedNodeError):
        receive("inbox.accept", body)
    with write("agent.db") as conn:
        assert conn.execute("SELECT principal, body FROM received").fetchall() == [
            (f"agent:{AGENT}", body)
        ]
