from asyncio import Server
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.cluster.authority.peer_contract.cluster_read import (
    ClusterReadError,
    ClusterReadQuery,
    OwnerPlacementEvidence,
    OwnerReadPage,
    OwnerReadRow,
    OwnerReadScope,
    SignedClusterRead,
    SignedPlacement,
    VerifiedOwnerReadPage,
    create_cluster_read_request,
    sign_cluster_read_reply,
    verify_cluster_read_reply,
    verify_owner_read_page,
)
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink, PlacementPrefix
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_link,
    signed_membership,
    signed_origin,
    verified_placement,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    ClusterTrust,
    NodeKey,
    PeerContractError,
)
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from ..peer.cluster_read import (
    CLUSTER_READ_PEER_PATH,
    MAX_CLUSTER_READ_PACKET_BYTES,
    MAX_CLUSTER_READ_REQUEST_BYTES,
    ClusterReadCollector,
    cluster_read_exchange,
    cluster_read_peer_route,
)
from ..peer.read_floor import SQLiteReadFloor

_NODES = frozenset({"air", "mini"})
_QUERY = ClusterReadQuery(kind="schedules")
_PATH = ("POST", CLUSTER_READ_PEER_PATH)


def _trust() -> ClusterTrust:
    return verify_document(
        signed_membership(nodes=tuple(NodeKey(node, public_key(KEYS[node])) for node in _NODES))
    )


def _proof(*links: PlacementLink) -> OwnerPlacementEvidence:
    return OwnerPlacementEvidence(
        agent=links[0].agent,
        links=tuple(
            SignedPlacement(payload=link.signing_bytes().decode(), signature=link.signature.hex())
            for link in links
        ),
    )


def _page(
    node: str,
    public_id: int,
    proof: OwnerPlacementEvidence,
    *,
    revision: int = 3,
    paused: bool = False,
) -> OwnerReadPage:
    generation = len(proof.links) - 1
    return OwnerReadPage(
        scopes=(
            OwnerReadScope(agent=None, generation=0, revision=5, paused=paused),
            OwnerReadScope(agent=proof.agent, generation=generation, revision=revision),
        ),
        rows=(
            OwnerReadRow(
                agent=proof.agent,
                generation=generation,
                values={"id": public_id, "machine": node, "name": f"Synthetic {node}"},
            ),
        ),
        placements=(proof,),
    )


def _mini_page() -> OwnerReadPage:
    return _page("mini", 1, _proof(signed_origin("mini")))


def _air_page(*, revision: int = 3) -> OwnerReadPage:
    origin = signed_link(
        index=0,
        owner="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    return _page("air", 2, _proof(origin), revision=revision, paused=True)


async def _authorize(query: ClusterReadQuery, pages: tuple[VerifiedOwnerReadPage, ...]) -> None:
    assert query == _QUERY
    covered = {
        scope.agent for page in pages for scope in page.page.scopes if scope.agent is not None
    }
    if covered != {AGENT, OTHER_AGENT}:
        raise ClusterReadError("authoritative Agent coverage is incomplete")


def _floor(path: Path) -> SQLiteReadFloor:
    return SQLiteReadFloor(database=path, gate=Lock(), darwin=False, timeout_s=2)


@asynccontextmanager
async def _two_peers(
    tmp_path: Path, state: dict[str, OwnerReadPage]
) -> AsyncGenerator[tuple[ClusterReadCollector, ClusterReadCollector, dict[str, httpx.URL]]]:
    trust = _trust()
    endpoints: dict[str, httpx.URL] = {}
    nonce = count()

    async def mini(query: ClusterReadQuery) -> OwnerReadPage:
        assert query == _QUERY
        return state["mini"]

    async def air(query: ClusterReadQuery) -> OwnerReadPage:
        assert query == _QUERY
        return state["air"]

    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        exchange = cluster_read_exchange(AgentMessagePeerExchange(client, endpoints.__getitem__))
        listeners: list[Server] = []
        try:
            for node, project in (("mini", mini), ("air", air)):
                route = cluster_read_peer_route(
                    node=node,
                    allowed=_NODES,
                    read_trust=lambda: trust,
                    project=project,
                    sign=KEYS[node].sign,
                )
                server = await start_daemon_http(
                    host="127.0.0.1",
                    port=0,
                    health_response=lambda: (200, b"{}"),
                    extra_routes={_PATH: route},
                    body_limits={_PATH: MAX_CLUSTER_READ_REQUEST_BYTES},
                )
                listeners.append(server)
                match object_of(server.sockets[0].getsockname):
                    case (str(), int() as port):
                        pass
                    case _:
                        raise AssertionError("listener requires a bound TCP port")
                endpoints[node] = httpx.URL(f"http://127.0.0.1:{port}")
            yield (
                ClusterReadCollector(
                    node="mini",
                    expected_nodes=_NODES,
                    read_trust=lambda: trust,
                    sign=KEYS["mini"].sign,
                    nonce=lambda: f"{next(nonce):064x}",
                    exchange=exchange,
                    read_local=mini,
                    authorize_pages=_authorize,
                    floor=_floor(tmp_path / "mini.db"),
                ),
                ClusterReadCollector(
                    node="air",
                    expected_nodes=_NODES,
                    read_trust=lambda: trust,
                    sign=KEYS["air"].sign,
                    nonce=lambda: f"{next(nonce):064x}",
                    exchange=exchange,
                    read_local=air,
                    authorize_pages=_authorize,
                    floor=_floor(tmp_path / "air.db"),
                ),
                endpoints,
            )
        finally:
            for server in listeners:
                server.close()
                await server.wait_closed()


async def test_two_signed_http_nodes_include_paused_and_refuse_missing_node(tmp_path: Path) -> None:
    state = {"mini": _mini_page(), "air": _air_page()}
    async with _two_peers(tmp_path, state) as (mini, air, endpoints):
        from_mini = await mini.collect(_QUERY)
        from_air = await air.collect(_QUERY)
        assert from_mini == from_air
        assert tuple(page.node for page in from_mini) == ("air", "mini")
        assert from_mini[0].page.scopes[0].paused
        assert {row.values["id"] for page in from_mini for row in page.page.rows} == {1, 2}

        del endpoints["air"]
        with pytest.raises(ClusterReadError, match="complete cluster projection"):
            _ = await mini.collect(_QUERY)

        narrowed = replace(mini, expected_nodes=frozenset({"mini"}))
        with pytest.raises(ClusterReadError, match="every active signed node"):
            _ = await narrowed.collect(_QUERY)


async def test_revision_floor_refuses_rollback_and_equivocation_after_cold_open(
    tmp_path: Path,
) -> None:
    state = {"mini": _mini_page(), "air": _air_page(revision=12)}
    async with _two_peers(tmp_path, state) as (mini, _, _):
        _ = await mini.collect(_QUERY)
        cold = replace(mini, floor=_floor(tmp_path / "mini.db"))
        state["air"] = _air_page(revision=11)
        with pytest.raises(ClusterReadError, match="precedes or conflicts"):
            _ = await cold.collect(_QUERY)

        equivocal = _air_page(revision=12)
        wrong_row = equivocal.rows[0].model_copy(
            update={"values": {**equivocal.rows[0].values, "name": "Different at same revision"}}
        )
        state["air"] = equivocal.model_copy(update={"rows": (wrong_row,)})
        with pytest.raises(ClusterReadError, match="equal cluster read revision"):
            _ = await cold.collect(_QUERY)

        state["air"] = _air_page(revision=13)
        assert len(await cold.collect(_QUERY)) == 2


async def test_http_refuses_partial_duplicate_and_changing_evidence_without_advancing_floor(
    tmp_path: Path,
) -> None:
    state = {"mini": _mini_page(), "air": _air_page()}
    async with _two_peers(tmp_path, state) as (mini, _, _):
        original = state["air"]
        state["air"] = OwnerReadPage(scopes=(original.scopes[0],), rows=(), placements=())
        with pytest.raises(ClusterReadError, match="coverage is incomplete"):
            _ = await mini.collect(_QUERY)
        state["air"] = _page("air", 1, original.placements[0], revision=50, paused=True)
        with pytest.raises(ClusterReadError, match="same public identifier"):
            _ = await mini.collect(_QUERY)

        observations = count(40)

        async def changing(node: str, request: bytes) -> bytes:
            state["air"] = _air_page(revision=next(observations))
            return await mini.exchange(node, request)

        with pytest.raises(ClusterReadError, match="changed between coverage"):
            _ = await replace(mini, exchange=changing).collect(_QUERY)
        state["air"] = original
        assert len(await mini.collect(_QUERY)) == 2


async def test_scope_revision_can_restart_on_signed_handoff_but_old_owner_cannot_return(
    tmp_path: Path,
) -> None:
    mini_original, air_original = _mini_page(), _air_page()
    state = {"mini": mini_original, "air": air_original}
    async with _two_peers(tmp_path, state) as (mini, _, _):
        _ = await mini.collect(_QUERY)
        origin = signed_origin("mini")
        moved = _page("air", 1, _proof(origin, signed_handoff(origin, "air")), revision=0)
        state["mini"] = OwnerReadPage(scopes=(mini_original.scopes[0],), rows=(), placements=())
        state["air"] = OwnerReadPage(
            scopes=(*air_original.scopes, moved.scopes[1]),
            rows=(*air_original.rows, *moved.rows),
            placements=(*air_original.placements, *moved.placements),
        )
        after = await mini.collect(_QUERY)
        assert len(after[0].page.placements) == 2
        state.update(mini=mini_original, air=air_original)
        cold = replace(mini, floor=_floor(tmp_path / "mini.db"))
        with pytest.raises(ClusterReadError, match="precedes or conflicts"):
            _ = await cold.collect(_QUERY)


async def test_cold_floor_rejects_authentic_placement_fork_with_identical_rows(
    tmp_path: Path,
) -> None:
    original = _air_page()
    state = {"mini": _mini_page(), "air": original}
    async with _two_peers(tmp_path, state) as (mini, _, _):
        _ = await mini.collect(_QUERY)
        fork = signed_link(
            index=0,
            owner="air",
            kind=LinkKind.BIRTH,
            previous=None,
            signer="air",
            agent=OTHER_AGENT,
        )
        state["air"] = original.model_copy(update={"placements": (_proof(fork),)})
        offered = verify_owner_read_page(_trust(), "air", _QUERY, state["air"])
        assert offered.page.rows == original.rows
        cold = replace(mini, floor=_floor(tmp_path / "mini.db"))
        with pytest.raises(ClusterReadError, match="placement precedes or conflicts"):
            _ = await cold.collect(_QUERY)


async def test_http_rejects_request_forgery_and_replayed_valid_reply(tmp_path: Path) -> None:
    state = {"mini": _mini_page(), "air": _air_page()}
    trust = _trust()
    async with _two_peers(tmp_path, state) as (mini, _, _):
        first = create_cluster_read_request(trust, "mini", "air", _QUERY, "0" * 64)
        forged = SignedClusterRead.sign(first, KEYS["evil"].sign)
        with pytest.raises(ConnectionError, match="peer refused"):
            _ = await mini.exchange("air", forged.wire())

        wrong_audience = create_cluster_read_request(trust, "mini", "mini", _QUERY, "0" * 64)
        with pytest.raises(ConnectionError, match="peer refused"):
            _ = await mini.exchange(
                "air", SignedClusterRead.sign(wrong_audience, KEYS["mini"].sign).wire()
            )

        stale_reply = await mini.exchange(
            "air", SignedClusterRead.sign(first, KEYS["mini"].sign).wire()
        )
        _ = verify_cluster_read_reply(
            trust, first, SignedClusterRead.model_validate_json(stale_reply)
        )

        async def replay(node: str, packet: bytes) -> bytes:
            assert node == "air" and packet
            return stale_reply

        with pytest.raises(ClusterReadError, match="this exact request"):
            _ = await replace(mini, exchange=replay, nonce=lambda: "f" * 64).collect(_QUERY)


async def test_http_refuses_oversized_signed_reply_without_publishing(tmp_path: Path) -> None:
    original = _air_page()
    row = original.rows[0]
    oversized = row.model_copy(
        update={"values": {**row.values, "name": "x" * MAX_CLUSTER_READ_PACKET_BYTES}}
    )
    state = {"mini": _mini_page(), "air": original.model_copy(update={"rows": (oversized,)})}
    async with _two_peers(tmp_path, state) as (mini, _, _):
        with pytest.raises(ClusterReadError, match="complete cluster projection"):
            _ = await mini.collect(_QUERY)
        assert not (tmp_path / "mini.db").exists()

        async def oversized_exchange(node: str, payload: bytes) -> bytes:
            assert node == "air" and payload
            return b"x" * (MAX_CLUSTER_READ_PACKET_BYTES + 1)

        client_bound = replace(mini, exchange=oversized_exchange)
        with pytest.raises(ClusterReadError, match="reply exceeds its limit"):
            _ = await client_bound.collect(_QUERY)
        assert not (tmp_path / "mini.db").exists()

        state["air"] = original
        assert len(await mini.collect(_QUERY)) == 2


def test_signed_read_checks_current_membership_placement_and_public_fields() -> None:
    trust = _trust()
    first = create_cluster_read_request(trust, "mini", "air", _QUERY, "0" * 64)
    newer = verify_document(
        signed_membership(version=2, previous=trust.revision, nodes=trust.revision.keys),
        held=trust.revision,
    )
    with pytest.raises(PeerContractError, match="identical signed membership"):
        _ = sign_cluster_read_reply(newer, first, _air_page(), KEYS["air"].sign)

    initial = signed_origin("mini")
    handoff = signed_handoff(initial, "air")
    held = verified_placement(initial, handoff)

    def known(agent: UUID) -> PlacementPrefix:
        assert agent == AGENT
        return held

    with pytest.raises(ClusterReadError, match="stale or belongs"):
        _ = verify_owner_read_page(trust, "mini", _QUERY, _mini_page(), held_placement=known)
    moved = _page("air", 1, _proof(initial, handoff), revision=0)
    assert verify_owner_read_page(trust, "air", _QUERY, moved).placements == (held,)

    stale_scope = moved.scopes[1].model_copy(update={"generation": 0})
    with pytest.raises(ClusterReadError, match="stale placement generation"):
        _ = verify_owner_read_page(
            trust,
            "air",
            _QUERY,
            moved.model_copy(update={"scopes": (moved.scopes[0], stale_scope)}),
        )
    row = moved.rows[0].model_copy(update={"values": {**moved.rows[0].values, "script": "hidden"}})
    with pytest.raises(ClusterReadError, match="public field"):
        _ = verify_owner_read_page(trust, "air", _QUERY, moved.model_copy(update={"rows": (row,)}))
