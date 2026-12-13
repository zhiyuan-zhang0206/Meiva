import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.agents.incarnation.owner_sdk import ReadAgentDirectory
from base.cluster.authority.peer_contract.cluster_read import ClusterReadError
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAgentAliases,
    legacy_alias_payload,
    verify_legacy_aliases,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import MembershipDocument, NodeKey
from base.daemon.http_transport import RouteHandler, start_daemon_http
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.cluster_read import (
    LocalClusterProjection,
    cluster_read_peer,
    local_cluster_projection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    DirectoryFacts,
    NodeConfig,
    PeerConfig,
    RouteConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.cluster_read import (
    CLUSTER_READ_PEER_PATH,
    MAX_CLUSTER_READ_REQUEST_BYTES,
)

_NAMES = ("mini", "air", "mba", "evil")
_ACTIVE = 8014
_LEGACY = 9526
_DUE = datetime(2026, 12, 13, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        raise AssertionError(f"Directory query unexpectedly woke {agent}")


def _agent(number: int) -> UUID:
    return UUID(f"01953a6b-a07b-7928-88ad-{number:012x}")


def _doc(record: PlacementLink) -> SignedDocument:
    return SignedDocument(payload=record.signing_bytes().decode(), signature=record.signature.hex())


def _configured(tmp: Path) -> dict[str, LocalClusterProjection]:
    membership = signed_membership(
        nodes=tuple(NodeKey(name, public_key(KEYS[name])) for name in _NAMES)
    )
    trust = verify_document(membership)
    root = public_key(KEYS["operator"])
    cut = "a" * 64
    payload = legacy_alias_payload(CLUSTER, cut, ((i, _agent(i)) for i in range(1, _LEGACY + 1)))
    aliases = verify_legacy_aliases(
        trust, payload, KEYS["operator"].sign(payload), expected_cut=cut
    )
    plans = {
        number: signed_link(
            index=0,
            owner=_NAMES[number % len(_NAMES)],
            kind=LinkKind.ORIGIN,
            previous=None,
            signer="operator",
            agent=_agent(number),
        )
        for number in range(1, _ACTIVE + 1)
    }
    return {
        name: _projection(tmp / name, name, root, trust.revision.digest, plans, aliases, membership)
        for name in _NAMES
    }


def _projection(
    home: Path,
    name: str,
    root: bytes,
    genesis: str,
    plans: dict[int, PlacementLink],
    aliases: LegacyAgentAliases,
    membership: MembershipDocument,
) -> LocalClusterProjection:
    home.mkdir()
    state = home / "agents"
    state.mkdir()
    node = OwnerLocalNode(
        state, home / "node.db", MembershipLog(CLUSTER, root, genesis), name, False, 3, Lock()
    )
    writes = OwnerLocalWrites(node, lambda _caller, _target: False, _NoWake())
    writes.append_membership(membership)
    local = {i: plan for i, plan in plans.items() if plan.owner_node == name}
    agents = [
        AgentConfig(
            agent=plan.agent,
            placement=[_doc(plan)],
            workspace=home,
            activate=True,
            directory_facts=DirectoryFacts(
                label=f"Agent fixture {i}",
                spawner="fixture",
                display_to_user=i % 2 == 0,
                last_active_at=_DUE,
            ),
        )
        for i, plan in local.items()
    ]
    routes = [
        RouteConfig(agent=plan.agent, placement=[_doc(plan)])
        for plan in plans.values()
        if plan.owner_node != name
    ]
    config = NodeConfig(
        node=name,
        cluster=CLUSTER,
        operator_key=root.hex(),
        genesis_digest=genesis,
        membership=[
            SignedDocument(
                payload=membership.signing_bytes().decode(), signature=membership.signature.hex()
            )
        ],
        enable_sdk=True,
        claude=Path("/bin/sh"),
        claude_config_dir=home,
        agents=agents,
        routes=routes,
        port=1,
        local_token_file=home / "unused",
        peer=PeerConfig(
            port=2,
            node_key_file=home / "unused",
            endpoints={remote: "http://127.0.0.1:2" for remote in _NAMES if remote != name},
        ),
    )
    for number in (42, *range(_ACTIVE - 1220, _ACTIVE + 1)):
        plan = plans[number]
        (state / str(plan.agent)).mkdir()
        change = writes.activate if plan.owner_node == name else writes.observe
        change(plan.agent, (plan,))
    projection = local_cluster_projection(
        config,
        node,
        aliases,
        frozenset(plan.agent for plan in local.values()),
        euid=0,
        has_nonce=True,
    )
    assert projection is not None and not projection.full_reads
    assert len(projection.collaboration_roster) == _ACTIVE
    return projection


async def test_configured_directory_bounded_at_four_node_roster_scale(
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    projections = await asyncio.to_thread(_configured, tmp_path)
    endpoints: dict[str, httpx.URL] = {}
    sizes: list[int] = []
    nonce = count()
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(timeout=5, trust_env=False))
        exchange = AgentMessagePeerExchange(client, endpoints.__getitem__)
        peers = {
            name: cluster_read_peer(
                projection, exchange, KEYS[name].sign, lambda: f"{next(nonce):064x}"
            )
            for name, projection in projections.items()
        }
        route = ("POST", CLUSTER_READ_PEER_PATH)
        servers: dict[str, asyncio.Server] = {}
        for name, peer in peers.items():

            async def measured(
                raw: bytes, route_handler: RouteHandler = peer.route
            ) -> tuple[int, bytes, str]:
                result = await route_handler(raw)
                sizes.append(len(result[1]))
                return result

            server = await start_daemon_http(
                host="127.0.0.1",
                port=0,
                health_response=lambda: (200, b"{}"),
                extra_routes={route: measured},
                body_limits={route: MAX_CLUSTER_READ_REQUEST_BYTES},
            )
            _ = await stack.enter_async_context(server)
            servers[name] = server
            address = object_of(server.sockets[0].getsockname)
            match address:
                case (str() as host, int() as port):
                    endpoints[name] = httpx.URL(f"http://{host}:{port}")
                case _:
                    raise AssertionError("fixture server did not bind IPv4")
        directory = peers["mini"].directory
        loop = asyncio.get_running_loop()
        launched = loop.time()
        first = await directory.read_collaborators(ReadAgentDirectory(limit=200))
        record_property("first_page_seconds", round(loop.time() - launched, 3))
        assert [row.agent_id for row in first.agents] == list(range(_ACTIVE, _ACTIVE - 200, -1))
        assert first.next_cursor == _ACTIVE - 199
        assert first.scope == "configured" and first.uncovered_legacy_count == _LEGACY - _ACTIVE
        launched = loop.time()
        second = await directory.read_collaborators(
            ReadAgentDirectory(limit=200, before_id=first.next_cursor)
        )
        record_property("next_page_seconds", round(loop.time() - launched, 3))
        assert [row.agent_id for row in second.agents] == list(
            range(_ACTIVE - 200, _ACTIVE - 400, -1)
        )
        record_property("max_peer_response_bytes", max(sizes))
        assert len(sizes) == 2 * (len(_NAMES) - 1) and max(sizes) < 2 << 20
        match_page = await directory.read_collaborators(
            ReadAgentDirectory(query="#42", display_to_user=True)
        )
        assert [row.agent_id for row in match_page.agents] == [42]
        with pytest.raises(ClusterReadError):
            _ = await directory.read(ReadAgentDirectory(limit=1))
        wrong_roster = replace(projections["mini"], roster_digest="0" * 64)
        different = cluster_read_peer(
            wrong_roster, exchange, KEYS["mini"].sign, lambda: f"{next(nonce):064x}"
        ).directory
        with pytest.raises(ClusterReadError, match="disagree"):
            _ = await different.read_collaborators(ReadAgentDirectory(limit=1))
        servers["air"].close()
        await servers["air"].wait_closed()
        with pytest.raises(ClusterReadError):
            _ = await directory.read_collaborators(ReadAgentDirectory(limit=1))
