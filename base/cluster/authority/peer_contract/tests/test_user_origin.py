from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from shutil import copyfile
from typing import cast
from uuid import UUID

import pytest

from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    signed_request,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    InvalidSignatureError,
    RevokedNodeError,
    StaleMembershipError,
    UnknownNodeError,
    UserIngressNotAuthorizedError,
    WrongClusterError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    canonical_read_state_body,
    verify_user_origin,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.host.boundary.untyped import object_of

_MARK = canonical_read_state_body(ReadStateAction.MARK)
_ACTION = ReadStateAction.MARK


def _sign(request: UserOriginRequest) -> UserOriginRequest:
    return replace(request, signature=KEYS[request.ingress_node].sign(request.signing_bytes()))


def _request(
    trust: ClusterTrust,
    *,
    ingress: str = "laptop-air",
    receiver: str = "mini",
    generation: int = 0,
    body: bytes = _MARK,
    action: ReadStateAction = _ACTION,
) -> UserOriginRequest:
    return _sign(
        UserOriginRequest(
            cluster_id=CLUSTER,
            ingress_node=ingress,
            audience_node=receiver,
            principal_kind="cluster",
            principal_subject="administrator",
            target_agent=AGENT,
            routed_generation=generation,
            action=action,
            operation_key="read-state-once",
            body_digest=body_digest(body),
            membership_version=trust.revision.version,
            membership_digest=trust.revision.digest,
            signature=b"",
        )
    )


def _trusted_ingress() -> ClusterTrust:
    return verify_document(signed_membership(user_read_state_ingress=frozenset({"laptop-air"})))


def test_user_origin_has_a_narrow_operator_signed_grant() -> None:
    trust = _trusted_ingress()
    good = _request(trust)
    verified = verify_user_origin(
        trust, good, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
    )
    assert verified.principal == "cluster:administrator" and verified.body == _MARK
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = verify_user_origin(
            trust,
            _request(trust, ingress="air"),
            local_node="mini",
            target_agent=AGENT,
            action=_ACTION,
            body=_MARK,
        )
    with pytest.raises(UnknownNodeError):
        _ = verify_document(signed_membership(user_read_state_ingress=frozenset({"not-enrolled"})))
    with pytest.raises(InvalidSignatureError):
        _ = verify_document(
            replace(signed_membership(), user_read_state_ingress=frozenset({"laptop-air"}))
        )
    with pytest.raises(UserOriginScopeError):
        _ = verify_user_origin(
            trust,
            _sign(replace(good, principal_subject="other")),
            local_node="mini",
            target_agent=AGENT,
            action=_ACTION,
            body=_MARK,
        )


def test_same_node_read_state_uses_the_identical_signed_proof() -> None:
    trust = verify_document(signed_membership(user_read_state_ingress=frozenset({"mini"})))
    signed = _request(trust, ingress="mini", receiver="mini")
    proof = verify_user_origin(
        trust, signed, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
    )
    assert proof.request.ingress_node == proof.request.audience_node == "mini"
    assert proof.principal == "cluster:administrator"


def test_user_origin_rechecks_current_membership_and_revocation() -> None:
    trust = _trusted_ingress()
    old_proof = _request(trust)
    current = verify_document(
        signed_membership(
            version=2,
            previous=trust.revision,
            user_read_state_ingress=frozenset({"laptop-air"}),
            revoked=frozenset({"laptop-air"}),
        ),
        held=trust.revision,
    )
    with pytest.raises(RevokedNodeError):
        _ = verify_user_origin(
            current, old_proof, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
        )
    unchanged = verify_document(
        signed_membership(
            version=2, previous=trust.revision, user_read_state_ingress=frozenset({"laptop-air"})
        ),
        held=trust.revision,
    )
    with pytest.raises(StaleMembershipError):
        _ = verify_user_origin(
            unchanged, old_proof, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
        )
    refreshed = _request(unchanged)
    assert (
        verify_user_origin(
            unchanged, refreshed, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
        ).request
        == refreshed
    )


def test_agent_proof_and_unrelated_management_actions_cannot_authorize_read_state() -> None:
    trust = _trusted_ingress()
    member = signed_request(sender="laptop-air", action="mark", body=_MARK)
    with pytest.raises(UserOriginScopeError, match="signed user origin"):
        _ = verify_user_origin(
            trust,
            cast(UserOriginRequest, cast(object, member)),
            local_node="mini",
            target_agent=AGENT,
            action=_ACTION,
            body=_MARK,
        )
    good = _request(trust)
    with pytest.raises(InvalidSignatureError):
        _ = verify_user_origin(
            trust,
            replace(good, signature=member.signature),
            local_node="mini",
            target_agent=AGENT,
            action=_ACTION,
            body=_MARK,
        )
    with pytest.raises(UserOriginScopeError, match="outside"):
        _ = verify_user_origin(
            trust,
            good,
            local_node="mini",
            target_agent=AGENT,
            action=cast(ReadStateAction, cast(object, "admin.rotate")),
            body=_MARK,
        )


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"cluster_id": "foreign"}, WrongClusterError),
        ({"audience_node": "air"}, UserOriginScopeError),
        ({"target_agent": OTHER_AGENT}, UserOriginScopeError),
        ({"action": ReadStateAction.CLEAR}, UserOriginScopeError),
        ({"routed_generation": 1}, InvalidSignatureError),
        ({"operation_key": "different"}, InvalidSignatureError),
    ],
)
def test_user_origin_scope_cannot_be_substituted(
    updates: dict[str, object], error: type[Exception]
) -> None:
    trust = _trusted_ingress()
    request = replace(_request(trust), **updates)
    with pytest.raises(error):
        _ = verify_user_origin(
            trust, request, local_node="mini", target_agent=AGENT, action=_ACTION, body=_MARK
        )


@pytest.mark.parametrize(
    ("action", "body"),
    [
        (ReadStateAction.ADVANCE_SEEN, b'{"action":"advance_seen","up_to_id":42}'),
        (ReadStateAction.MARK, b'{"action":"mark"}'),
        (ReadStateAction.CLEAR, b'{"action":"clear","observed_revision":"17"}'),
    ],
)
def test_exact_canonical_read_state_bodies_are_accepted(
    action: ReadStateAction, body: bytes
) -> None:
    trust = _trusted_ingress()
    _ = verify_user_origin(
        trust,
        _request(trust, body=body, action=action),
        local_node="mini",
        target_agent=AGENT,
        action=action,
        body=body,
    )


@pytest.mark.parametrize(
    ("action", "malformed"),
    [
        (ReadStateAction.MARK, b'{"action": "mark"}'),
        (ReadStateAction.MARK, b'{"action":"mark","action":"mark"}'),
        (ReadStateAction.MARK, b'{"action":"mark","up_to_id":1}'),
        (ReadStateAction.CLEAR, b'{"action":"clear","observed_revision":"017"}'),
        (ReadStateAction.ADVANCE_SEEN, b'{"action":"advance_seen","up_to_id":true}'),
    ],
)
def test_even_signed_noncanonical_bodies_are_rejected(
    action: ReadStateAction, malformed: bytes
) -> None:
    trust = _trusted_ingress()
    proof = _request(trust, body=malformed, action=action)
    with pytest.raises(UserOriginScopeError):
        _ = verify_user_origin(
            trust, proof, local_node="mini", target_agent=AGENT, action=action, body=malformed
        )


@pytest.mark.parametrize(
    ("action", "body"),
    [
        (ReadStateAction.CLEAR, b'{"action":"clear","observed_revision":"0"}'),
        (ReadStateAction.CLEAR, b'{"action":"clear","observed_revision":"9223372036854775808"}'),
        (
            ReadStateAction.CLEAR,
            b'{"action":"clear","observed_revision":"999999999999999999999999"}',
        ),
        (ReadStateAction.ADVANCE_SEEN, b'{"action":"advance_seen","up_to_id":0}'),
        (ReadStateAction.ADVANCE_SEEN, b'{"action":"advance_seen","up_to_id":9223372036854775808}'),
    ],
)
def test_signed_values_outside_positive_sqlite_int64_are_rejected(
    action: ReadStateAction, body: bytes
) -> None:
    trust = _trusted_ingress()
    request = _request(trust, body=body, action=action)
    with pytest.raises(UserOriginScopeError):
        _ = verify_user_origin(
            trust, request, local_node="mini", target_agent=AGENT, action=action, body=body
        )


@pytest.mark.parametrize(
    ("action", "body"),
    [
        (ReadStateAction.CLEAR, b'{"action":"clear","observed_revision":"9223372036854775807"}'),
        (ReadStateAction.ADVANCE_SEEN, b'{"action":"advance_seen","up_to_id":9223372036854775807}'),
    ],
)
def test_signed_int64_ceiling_is_accepted(action: ReadStateAction, body: bytes) -> None:
    trust = _trusted_ingress()
    request = _request(trust, body=body, action=action)
    proof = verify_user_origin(
        trust, request, local_node="mini", target_agent=AGENT, action=action, body=body
    )
    assert proof.body == body


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)
def test_replayed_operation_survives_handoff_but_rejections_leave_no_writes(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"laptop-air", "mini"}))
    trust = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    mini, air = tmp_path / "mini.db", tmp_path / "air.db"
    mini_log, air_log = tmp_path / "mini-node.db", tmp_path / "air-node.db"
    old, new = (
        AgentAuthorityStore(CLUSTER, AGENT, "mini"),
        AgentAuthorityStore(CLUSTER, AGENT, "air"),
    )

    def write(path: Path):
        return write_transaction(path, darwin=False, timeout_s=0)

    for path in (mini_log, air_log):
        with write(path) as conn:
            log.create_schema(conn)
            log.append(conn, genesis)

    origin = signed_origin()
    with write(mini) as conn:
        old.create_schema(conn)
        old.activate(conn, trust=trust, chain=(origin,))
        _ = conn.execute(
            "CREATE TABLE receipts (principal TEXT, entry_key TEXT, body BLOB, "
            "PRIMARY KEY (principal, entry_key))"
        )
        _ = conn.execute("CREATE TABLE changes (body BLOB)")

    def receive(
        path: Path,
        node_log: Path,
        store: AgentAuthorityStore,
        request: UserOriginRequest,
        *,
        body: bytes = _MARK,
        target: UUID = AGENT,
        forbid_receipt_read: bool = False,
    ) -> bool:
        return _receive_read_state(
            path,
            node_log,
            store,
            log,
            request,
            body=body,
            target=target,
            forbid_receipt_read=forbid_receipt_read,
        )

    first = _request(trust)
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = receive(mini, mini_log, old, _request(trust, ingress="air"), forbid_receipt_read=True)
    with pytest.raises(InvalidSignatureError):
        _ = receive(mini, mini_log, old, first, body=b"{}", forbid_receipt_read=True)
    with pytest.raises(UserOriginScopeError):
        _ = receive(mini, mini_log, old, first, target=OTHER_AGENT, forbid_receipt_read=True)
    with write(mini) as conn:
        assert conn.execute("SELECT count(*) FROM receipts").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM changes").fetchone() == (0,)

    assert receive(mini, mini_log, old, first) and not receive(mini, mini_log, old, first)
    with write(mini) as conn:
        old.freeze_for_transfer(conn)
    _ = copyfile(mini, air)
    chain = (origin, signed_handoff(origin, "air"))
    with write(mini) as conn:
        old.observe(conn, trust=trust, chain=chain)
    with pytest.raises(UserOriginScopeError, match="current local owner"):
        _ = receive(mini, mini_log, old, first)
    with write(air) as conn:
        new.activate(conn, trust=trust, chain=chain)
    stale_route = _sign(replace(first, audience_node="air"))
    with pytest.raises(UserOriginScopeError, match="current local owner"):
        _ = receive(air, air_log, new, stale_route, forbid_receipt_read=True)
    rerouted = _sign(replace(first, audience_node="air", routed_generation=1))
    assert not receive(air, air_log, new, rerouted)
    with write(air_log) as conn:
        log.append(
            conn,
            signed_membership(
                version=2,
                previous=trust.revision,
                revoked=frozenset({"laptop-air"}),
                user_read_state_ingress=frozenset({"mini", "laptop-air"}),
            ),
        )
    with pytest.raises(RevokedNodeError):
        _ = receive(air, air_log, new, rerouted, forbid_receipt_read=True)
    with write(air) as conn:
        assert conn.execute("SELECT count(*) FROM receipts").fetchone() == (1,)
        assert conn.execute("SELECT body FROM changes").fetchall() == [(_MARK,)]


def _receive_read_state(
    path: Path,
    node_log: Path,
    store: AgentAuthorityStore,
    log: MembershipLog,
    request: UserOriginRequest,
    *,
    body: bytes,
    target: UUID,
    forbid_receipt_read: bool,
) -> bool:
    with write_transaction(node_log, darwin=False, timeout_s=0) as conn:
        committed = log.read(conn)
    assert committed is not None
    with write_transaction(path, darwin=False, timeout_s=0) as conn:
        if forbid_receipt_read:
            conn.set_authorizer(_deny_receipt_read)
        proof = verify_user_origin(
            committed,
            request,
            local_node=store.local_node,
            target_agent=target,
            action=_ACTION,
            body=body,
        )
        state = store.read(conn)
        if not state.writable or state.placement.generation != proof.request.routed_generation:
            raise UserOriginScopeError("operation is not routed to current local owner")
        key = (proof.principal, proof.request.operation_key)
        receipt = conn.execute(
            "SELECT body FROM receipts WHERE principal = ? AND entry_key = ?", key
        )
        existing = object_of(receipt.fetchone)
        if existing is not None:
            assert existing == (proof.body,)
            return False
        _ = conn.execute(
            "INSERT INTO receipts (principal, entry_key, body) VALUES (?, ?, ?)", (*key, proof.body)
        )
        _ = conn.execute("INSERT INTO changes (body) VALUES (?)", (proof.body,))
        return True


def _deny_receipt_read(action: int, table: str | None, *_args: str | None) -> int:
    if action == sqlite3.SQLITE_READ and table == "receipts":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK
