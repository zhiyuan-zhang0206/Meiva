from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    EMPTY,
    KEYS,
    OTHER_AGENT,
    cluster_trust,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verified_placement,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    MembershipGapError,
    PeerContractError,
    RevokedNodeError,
)
from base.db.sqlite.write import write_transaction


def _deny_commit(action: int, operation: str | None, *_args: str | None) -> int:
    if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def test_membership_log_recovers_only_signed_committed_history(tmp_path: Path) -> None:
    def write():
        return write_transaction(tmp_path / "host.db", darwin=False, timeout_s=0)

    genesis = signed_membership()
    held = verify_document(genesis).revision
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), held.digest)
    other_genesis = signed_membership(revoked=frozenset({"laptop-air"}))
    revoked = signed_membership(version=2, previous=held, revoked=frozenset({"laptop-air"}))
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
        _ = conn.execute("""
            CREATE TEMP TRIGGER fail_membership_head BEFORE UPDATE ON membership_head BEGIN
                SELECT RAISE(ABORT, 'head write failed');
            END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="head write failed"):
            log.append(conn, revoked)
    with write() as conn:
        loaded = log.read(conn)
        assert loaded is not None and loaded.revision == held
        log.append(conn, revoked)
        log.append(conn, revoked)
    with write() as conn:
        loaded = log.read(conn)
        assert (
            loaded is not None and loaded.revision == verify_document(revoked, held=held).revision
        )
        with pytest.raises(RevokedNodeError):
            log.append(conn, future)


def test_agent_authority_persists_scope_freeze_and_handoff_atomically(tmp_path: Path) -> None:
    def write():
        return write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=0)

    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    trust = cluster_trust()
    origin = signed_origin()
    next_host = signed_handoff(origin, "air")
    with write() as conn:
        store.create_schema(conn)
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT, "mini").read(conn)
    with pytest.raises(sqlite3.DatabaseError), write() as conn:
        store.activate(conn, trust=trust, chain=(origin,))
        conn.set_authorizer(_deny_commit)
    with write() as conn:
        assert store.read(conn) == AuthorityState(EMPTY, local_node="mini")
        store.activate(conn, trust=trust, chain=(origin,))
        assert store.read(conn).writable
        store.freeze_for_transfer(conn)
    with pytest.raises(sqlite3.DatabaseError), write() as conn:
        store.observe(conn, trust=trust, chain=(origin, next_host))
        conn.set_authorizer(_deny_commit)
    with write() as conn:
        assert store.read(conn) == AuthorityState(
            verified_placement(origin), AuthorityStatus.FROZEN, local_node="mini", host_node="mini"
        )
        _ = conn.execute("""
            CREATE TEMP TRIGGER fail_authority_update BEFORE UPDATE ON host_authority BEGIN
                SELECT RAISE(ABORT, 'authority write failed');
            END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="authority write failed"):
            store.observe(conn, trust=trust, chain=(origin, next_host))
    with write() as conn:
        assert store.read(conn) == AuthorityState(
            verified_placement(origin), AuthorityStatus.FROZEN, local_node="mini", host_node="mini"
        )
        store.observe(conn, trust=trust, chain=(origin, next_host))
    with write() as conn:
        state = store.read(conn)
        assert state == AuthorityState(
            verified_placement(origin, next_host),
            AuthorityStatus.RELINQUISHED,
            local_node="mini",
            host_node=next_host.host_node,
        )
        with pytest.raises(PeerContractError, match="requires active local"):
            store.freeze_for_transfer(conn)
        assert store.read(conn) == state
        _ = conn.execute("UPDATE host_authority SET status = 'invalid'")
        with pytest.raises(ValueError, match="invalid"):
            _ = store.read(conn)


@pytest.mark.parametrize(
    "corruption",
    [
        "DELETE FROM membership_log WHERE version = 2",
        "DELETE FROM membership_head",
        "UPDATE membership_head SET digest = 'wrong'",
    ],
)
def test_membership_read_rejects_inconsistent_committed_head(
    tmp_path: Path, corruption: str
) -> None:
    database = tmp_path / "host.db"
    genesis = signed_membership()
    held = verify_document(genesis).revision
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), held.digest)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        log.create_schema(conn)
        log.append(conn, genesis)
        log.append(conn, signed_membership(version=2, previous=held, revoked=frozenset({"air"})))
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        committed = log.read(conn)
        assert committed is not None and committed.revision.version == 2
        _ = conn.execute(corruption)
    with (
        write_transaction(database, darwin=False, timeout_s=0) as conn,
        pytest.raises(PeerContractError, match="committed head"),
    ):
        _ = log.read(conn)


def test_copied_active_authority_is_readable_without_foreign_write_rights(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    trust = cluster_trust()
    origin = signed_origin()
    source_store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    target_store = AgentAuthorityStore(CLUSTER, AGENT, "air")
    with write_transaction(source, darwin=False, timeout_s=0) as conn:
        source_store.create_schema(conn)
        source_store.activate(conn, trust=trust, chain=(origin,))
    with write_transaction(source, darwin=False, timeout_s=0) as conn:
        assert source_store.read(conn).writable
    _ = shutil.copyfile(source, target)
    with write_transaction(target, darwin=False, timeout_s=0) as conn:
        copied = target_store.read(conn)
        assert copied.status is AuthorityStatus.ACTIVE and copied.placement.host_node == "mini"
        assert not copied.writable
        with pytest.raises(PeerContractError, match="requires active local authority"):
            target_store.freeze_for_transfer(conn)
        handoff = signed_handoff(origin, "air")
        target_store.activate(conn, trust=trust, chain=(origin, handoff))
    with write_transaction(target, darwin=False, timeout_s=0) as conn:
        activated = target_store.read(conn)
        assert activated.writable and len(activated.placement.digests) == 2
