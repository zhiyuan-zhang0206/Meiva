import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from psycopg import sql

from base.agents.incarnation.identity import AgentDirectoryEntry, AgentIdentity, build_agent_uuid
from base.agents.observation.evidence import AgentObservation
from base.agents.observation.node_roster import (
    AuthorizedRosterSnapshot,
    NodeRosterSnapshot,
    PlacedAgentCard,
    advance_node_snapshot,
    project_roster,
)
from base.agents.observation.roster import AgentCard, AgentRoster, RosterNodeState
from base.agents.to_user.delivery.visibility import present_sql
from base.api_contracts.agent_contract import (
    AgentStatus,
    Harness,
    LivenessState,
    harness_capabilities,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.host.boundary.untyped import object_of
from gateway.agents.roster_read import AgentRosterAppState, node_roster_reader
from gateway.agents.router import router
from gateway.http.auth.request_principal import AuthPrincipal

_AT = datetime(2026, 12, 12, tzinfo=UTC)
_PRINCIPAL = AuthPrincipal("cluster", "administrator")


def _uuid(n: int) -> UUID:
    return build_agent_uuid(timestamp_ms=n, random_bytes=bytes(10))


def _directory(n: int) -> AgentDirectoryEntry:
    return AgentDirectoryEntry(AgentIdentity(_uuid(n), n), f"Agent {n}", "old-directory-node")


def _placement(n: int, owner: str, *links: str) -> PlacementPrefix:
    return PlacementPrefix("cluster", _uuid(n), owner, links or (f"birth-{n}",))


def _card(n: int) -> AgentCard:
    return AgentCard(
        agent_id=n,
        agent_uuid=_uuid(n),
        spawner="user",
        fork_source_agent_id=None,
        status=AgentStatus.RUNNING,
        harness=Harness.CODEX,
        capabilities=harness_capabilities("codex"),
        spawned_at=_AT,
        last_active_at=_AT,
        last_inbound_at=_AT,
        label=None,
        machine="old-card-node",
        supports_vision=None,
        llm_model=None,
        reasoning_effort=None,
        liveness_state=LivenessState.ONLINE,
        observation=AgentObservation(),
        has_pending_question=False,
    )


def _snapshot(
    local: NodeRosterSnapshot, peer: NodeRosterSnapshot, *, online: LivenessState
) -> AuthorizedRosterSnapshot:
    return AuthorizedRosterSnapshot(
        directory=(_directory(1), _directory(2), _directory(4)),
        placements={
            _uuid(1): _placement(1, "local"),
            _uuid(2): _placement(2, "peer"),
            _uuid(4): _placement(4, "missing"),
        },
        nodes={"local": local, "peer": peer},
        reachability={
            "local": LivenessState.ONLINE,
            "peer": online,
            "missing": LivenessState.ONLINE,
        },
        ancestors=(),
    )


def _card_with_seen_delivery_and_absent_row(card: AgentCard) -> AgentCard:
    with closing(sqlite3.connect(":memory:")) as connection:
        _ = connection.execute(
            "CREATE TABLE publications(id INTEGER, content TEXT, runtime_source_key TEXT)"
        )
        _ = connection.execute(
            "INSERT INTO publications VALUES (3, NULL, 'seen-ref'), (4, NULL, NULL)"
        )
        seen_id = 3
        assert connection.execute("SELECT MAX(id) FROM publications").fetchone() == (4,)
        query = sql.SQL(
            "SELECT EXISTS (SELECT 1 FROM publications p WHERE p.id > ? AND {})"
        ).format(present_sql("p", expanded=True))
        row = object_of(connection.execute(query.as_string(), (seen_id,)).fetchone)
        unread = row == (1,)
        return card.model_copy(
            update={"has_unread_user_messages": unread, "manual_unread_revision": "1"}
        )


@dataclass
class _RosterSource:
    snapshot: AuthorizedRosterSnapshot
    verified: bool = True
    calls: list[AuthPrincipal] = field(default_factory=list)

    async def read(self, principal: AuthPrincipal) -> AuthorizedRosterSnapshot:
        self.calls.append(principal)
        return self.snapshot


@pytest.fixture
def roster_client() -> Iterator[tuple[TestClient, _RosterSource]]:
    local = NodeRosterSnapshot(5, (PlacedAgentCard(_placement(1, "local"), _card(1)),))
    peer = NodeRosterSnapshot(
        8,
        (
            PlacedAgentCard(
                _placement(2, "peer"), _card_with_seen_delivery_and_absent_row(_card(2))
            ),
            PlacedAgentCard(_placement(3, "peer"), _card(3)),
        ),
    )
    source = _RosterSource(_snapshot(local, peer, online=LivenessState.OFFLINE))
    app = FastAPI()
    state = AgentRosterAppState()
    app.state = state
    state.read_agent_roster = node_roster_reader(source.read)
    app.include_router(router)

    @app.middleware("http")
    async def authenticate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if source.verified:
            request.state.auth_principal = _PRINCIPAL
        return await call_next(request)

    with TestClient(app) as client:
        yield client, source


def _read_roster(client: TestClient) -> AgentRoster:
    response = client.get("/api/agents/roster")
    assert response.status_code == 200
    return AgentRoster.model_validate_json(response.content)


def test_node_roster_requires_authentication(
    roster_client: tuple[TestClient, _RosterSource],
) -> None:
    client, source = roster_client
    source.verified = False
    assert client.get("/api/agents/roster").status_code == 401
    assert source.calls == []


def test_disconnected_node_roster_preserves_cards_and_attention(
    roster_client: tuple[TestClient, _RosterSource],
) -> None:
    client, source = roster_client
    roster = _read_roster(client)
    assert source.calls == [_PRINCIPAL]
    assert [agent.agent_uuid for agent in roster.agents] == [_uuid(1), _uuid(2)]
    remote = roster.agents[1]
    assert remote.liveness_state is LivenessState.OFFLINE
    assert remote.machine == "peer"
    assert remote.manual_unread_revision == "1"
    assert remote.status is AgentStatus.RUNNING
    assert not remote.has_unread_user_messages
    assert roster.nodes == {
        "local": RosterNodeState(watermark="5", liveness_state=LivenessState.ONLINE),
        "peer": RosterNodeState(watermark="8", liveness_state=LivenessState.OFFLINE),
        "missing": RosterNodeState(watermark=None, liveness_state=LivenessState.ONLINE),
    }


def test_node_roster_honors_revocation_while_a_node_is_offline(
    roster_client: tuple[TestClient, _RosterSource],
) -> None:
    client, source = roster_client
    assert _read_roster(client).agents[1].agent_uuid == _uuid(2)
    source.snapshot = replace(source.snapshot, directory=(_directory(1),))
    revoked = _read_roster(client)
    assert [agent.agent_id for agent in revoked.agents] == [1]
    assert revoked.nodes == {
        "local": RosterNodeState(watermark="5", liveness_state=LivenessState.ONLINE),
    }
    assert source.calls == [_PRINCIPAL] * 2


def test_reconnection_changes_liveness_without_advancing_projection(
    roster_client: tuple[TestClient, _RosterSource],
) -> None:
    client, source = roster_client
    local, peer = source.snapshot.nodes["local"], source.snapshot.nodes["peer"]
    source.snapshot = _snapshot(local, peer, online=LivenessState.ONLINE)
    connected = _read_roster(client)
    assert connected.nodes is not None
    assert connected.nodes["peer"] == RosterNodeState(
        watermark="8", liveness_state=LivenessState.ONLINE
    )
    assert connected.agents[1].manual_unread_revision == "1"

    refreshed_peer = advance_node_snapshot(peer, NodeRosterSnapshot(9, ()))
    source.snapshot = _snapshot(local, refreshed_peer, online=LivenessState.ONLINE)
    refreshed = _read_roster(client)
    assert refreshed.nodes is not None
    assert refreshed.nodes["peer"].watermark == "9"
    assert [agent.agent_id for agent in refreshed.agents] == [1]
    assert source.calls == [_PRINCIPAL] * 2


def test_node_snapshot_ignores_duplicates_and_reordering() -> None:
    peer = NodeRosterSnapshot(8, (PlacedAgentCard(_placement(2, "peer"), _card(2)),))
    assert advance_node_snapshot(peer, replace(peer)) is peer
    assert advance_node_snapshot(peer, NodeRosterSnapshot(7, ())) is peer
    with pytest.raises(ValueError, match="conflicting roster snapshots"):
        _ = advance_node_snapshot(peer, NodeRosterSnapshot(8, ()))


@pytest.mark.parametrize("card_uuid", [None, _uuid(3)])
def test_node_card_rejects_missing_or_mismatched_uuid(card_uuid: UUID | None) -> None:
    card = _card(2).model_copy(
        update={
            "agent_uuid": card_uuid,
            "manual_unread_revision": "13",
            "has_pending_question": True,
        }
    )
    with pytest.raises(ValueError, match="node roster card UUID must match"):
        _ = PlacedAgentCard(_placement(2, "peer"), card)


def test_node_card_rejects_non_v7_uuid_even_when_placement_matches() -> None:
    legacy_uuid = UUID("00000000-0000-4000-8000-000000000002")
    placement = replace(_placement(2, "peer"), agent=legacy_uuid)
    card = _card(2).model_copy(update={"agent_uuid": legacy_uuid})
    with pytest.raises(ValueError, match="UUIDv7"):
        _ = PlacedAgentCard(placement, card)


@pytest.mark.parametrize("invalid_watermark", [True, "9", -1, MAX_SEQ + 1])
def test_invalid_node_watermark_leaves_cached_card_visible(
    invalid_watermark: object, roster_client: tuple[TestClient, _RosterSource]
) -> None:
    client, source = roster_client
    local, peer = source.snapshot.nodes["local"], source.snapshot.nodes["peer"]
    source.snapshot = _snapshot(local, peer, online=LivenessState.ONLINE)
    with pytest.raises(ValueError):
        bad = NodeRosterSnapshot(cast(int, invalid_watermark), ())
        source.snapshot = _snapshot(
            local, advance_node_snapshot(peer, bad), online=LivenessState.ONLINE
        )

    still_cached = _read_roster(client)
    assert still_cached.nodes is not None
    assert still_cached.nodes["peer"] == RosterNodeState(
        watermark="8", liveness_state=LivenessState.ONLINE
    )
    assert still_cached.agents[1].manual_unread_revision == "1"

    fresh = advance_node_snapshot(peer, NodeRosterSnapshot(MAX_SEQ, peer.cards))
    source.snapshot = _snapshot(local, fresh, online=LivenessState.ONLINE)
    refreshed = _read_roster(client)
    assert refreshed.nodes is not None
    assert refreshed.nodes["peer"] == RosterNodeState(
        watermark=str(MAX_SEQ), liveness_state=LivenessState.ONLINE
    )
    assert refreshed.agents[1].agent_uuid == _uuid(2)


def test_node_roster_rejects_a_stale_owner_after_transfer() -> None:
    old = _placement(2, "peer")
    new = _placement(2, "local", *old.digests, "handoff")
    peer = NodeRosterSnapshot(19, (PlacedAgentCard(old, _card(2)),))
    local = NodeRosterSnapshot(2, ())
    snapshot = replace(
        _snapshot(local, peer, online=LivenessState.ONLINE),
        placements={_uuid(2): new},
    )
    assert project_roster(snapshot).agents == []
    local = advance_node_snapshot(local, NodeRosterSnapshot(3, (PlacedAgentCard(new, _card(2)),)))
    result = project_roster(replace(snapshot, nodes={"local": local, "peer": peer}))
    assert len(result.agents) == 1
    assert result.agents[0].agent_uuid == _uuid(2)
    assert result.agents[0].machine == "local"
