import sqlite3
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
from base.agents.to_user.delivery.sqlite_store import append_publication_content
from base.cluster.authority.peer_contract.membership_store import MembershipLog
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
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"publication read state must not wake agent {agent}")


def _host(path: Path) -> tuple[OwnerLocalWrites, ClusterTrust]:
    (path / str(AGENT)).mkdir()
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini", "laptop-air"}))
    trust = verify_document(genesis)
    log = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = OwnerLocalNode(path, path / "node.db", log, "mini", False, 0, Lock())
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
