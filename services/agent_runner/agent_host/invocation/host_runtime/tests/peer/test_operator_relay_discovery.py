"""Operator relay without per-Agent grants: discovery, refusal and the 404 boundary."""

import hashlib
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.to_user.steps.host_store import write_agent_steps
from base.api_contracts.agent_contract import Harness
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.api_contracts.user_delivery import StepItemIn
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import canonical_json
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
    OperatorActivity,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_relay import (
    NOT_HOSTED_HERE,
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
    OPERATOR_DIRECTORY_PATH,
    OPERATOR_PEER_PATH,
    OPERATOR_ROSTER_PATH,
)
from services.agent_runner.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_operator_routes,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.browser_http.server import local_route_caller

_NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
_SPAWNED = UUID("0190a000-0000-7000-8000-000000011614")
_UNKNOWN = UUID("0190a000-0000-7000-8000-000000099999")
_SEND_ID = UUID("00000000-0000-4000-9000-00000000f01c")
_JSON = TypeAdapter(dict[str, object])
_GATEWAY = "g" * 40


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _no_schedules(_agent: UUID, _generation: int) -> tuple[()]:
    return ()


async def _no_execute(_request: HostTurnInput) -> HostTurnResult:
    raise AssertionError("not executed")


def _node(home: Path, name: str) -> HostLocalWrites:
    home.mkdir(parents=True)
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    writes = HostLocalWrites(
        HostLocalNode(home, home / "node.db", log, name, False, 2, Lock()),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    writes.append_membership(membership)
    return writes


def _routes(writes: HostLocalWrites, harnesses: dict[UUID, Harness]) -> LocalRoutes:
    return LocalRoutes(
        writes,
        HostTurnExecutor(writes, _no_execute, lambda: _NOW),
        harnesses,
        OriginPrincipal(f"operator:{writes.node.membership.cluster_id}"),
        {},
        0,
        {},
        {},
        steps=HostSteps(writes, lambda: _NOW),
    )


def _relay(
    writes: HostLocalWrites,
    routes: LocalRoutes,
    hosted: list[UUID],
    exchange: AgentMessagePeerExchange | None,
    peers: frozenset[str] = frozenset(),
) -> OperatorRelay:
    harnesses = dict.fromkeys(hosted, Harness.CLAUDE_CODE)
    activity = OperatorActivity(writes, harnesses, None, _no_schedules, {}, {}, lambda _: 0)
    return OperatorRelay(
        writes,
        routes.apply_operator,
        lambda: tuple(hosted),
        exchange,
        lambda: _NOW,
        activity.read,
        activity.children,
        peer_nodes=peers,
    )


@dataclass
class _Cluster:
    """Host B (`mini`) owns Agents; host A (`air`) serves the frontend and knows none of them."""

    home: Path
    host: HostLocalWrites
    host_routes: LocalRoutes
    host_relay: OperatorRelay
    hosted: list[UUID]
    harnesses: dict[UUID, Harness]
    gateway: httpx.AsyncClient
    offline: set[str] = field(default_factory=set[str])

    def spawn(self, agent: UUID) -> None:
        origin = signed_link(
            index=0, host="mini", kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, agent=agent
        )
        (self.home / str(agent)).mkdir()
        self.host.activate(agent, (origin,))
        record_local(self.host.node.node_database, self.host.node.local_node, agent)
        self.harnesses[agent] = Harness.CLAUDE_CODE
        with self.host.local_turn_transaction(agent, write=True) as (conn, _):
            _ = write_agent_steps(conn, [StepItemIn(title="Spawned", status="done")], now=_NOW)
        self.hosted.append(agent)


@asynccontextmanager
async def _cluster(tmp_path: Path) -> AsyncGenerator[_Cluster]:
    host = _node(tmp_path / "mini", "mini")
    harnesses: dict[UUID, Harness] = {}
    host_routes = _routes(host, harnesses)
    hosted: list[UUID] = []
    host_relay = _relay(host, host_routes, hosted, None)
    handlers = {
        OPERATOR_PEER_PATH: host_relay.receive,
        OPERATOR_DIRECTORY_PATH: host_relay.receive_directory,
        OPERATOR_ROSTER_PATH: host_relay.receive_roster,
    }
    offline: set[str] = set()

    async def peer(request: httpx.Request) -> httpx.Response:
        if "mini" in offline:
            raise httpx.ConnectError("peer offline", request=request)
        status, body, content_type = await handlers[request.url.path](request.content)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": content_type}
        )

    ingress = _node(tmp_path / "air", "air")
    ingress_routes = _routes(ingress, {})
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.MockTransport(peer))
        )
        exchange = AgentMessagePeerExchange(client, lambda _node: httpx.URL("https://mini.local"))
        ingress_relay = _relay(ingress, ingress_routes, [], exchange, frozenset({"mini"}))
        app = create_browser_app(
            local_route_caller(local_operator_routes(ingress_routes, None, ingress_relay)),
            gateway_token_digest=hashlib.sha256(_GATEWAY.encode("ascii")).hexdigest(),
            monotonic=lambda: 100.0,
            wall_clock=_NOW.timestamp,
            mint_session=lambda: "s" * 40,
        )
        gateway = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18280",
                headers={"Authorization": f"Bearer {_GATEWAY}"},
            )
        )
        yield _Cluster(
            tmp_path / "mini", host, host_routes, host_relay, hosted, harnesses, gateway, offline
        )


async def test_agent_spawned_on_another_host_is_readable_and_controllable_without_a_grant(
    tmp_path: Path,
) -> None:
    async with _cluster(tmp_path) as cluster:
        steps = f"/api/agents/{_SPAWNED}/steps?generation=0"
        assert (await cluster.gateway.get(steps)).status_code == 404

        cluster.spawn(_SPAWNED)
        read = await cluster.gateway.get(steps)
        assert read.status_code == 200, read.text
        assert '"Spawned"' in read.text

        sent = await cluster.gateway.post(
            f"/api/agents/{_SPAWNED}/inbox",
            params={"generation": 0},
            json={"operation_key": f"{NODE_SEND_OPERATION_PREFIX}{_SEND_ID}", "content": "hi"},
        )
        assert sent.status_code == 200, sent.text
        assert _JSON.validate_json(sent.content)["inserted"] is True
        stale = await cluster.gateway.get(f"/api/agents/{_SPAWNED}/steps?generation=1")
        assert stale.status_code == 409


async def test_unknown_agent_is_404_only_when_every_peer_answered(tmp_path: Path) -> None:
    async with _cluster(tmp_path) as cluster:
        cluster.spawn(_SPAWNED)
        unknown = f"/api/agents/{_UNKNOWN}/steps?generation=0"
        assert (await cluster.gateway.get(unknown)).status_code == 404
        cluster.offline.add("mini")
        assert (await cluster.gateway.get(unknown)).status_code == 503


async def test_host_refuses_non_members_and_answers_only_for_its_own_agents(
    tmp_path: Path,
) -> None:
    async with _cluster(tmp_path) as cluster:
        cluster.spawn(_SPAWNED)

        def call(ingress: str, agent: UUID) -> bytes:
            return canonical_json(
                {
                    "ingress": ingress,
                    "agent": str(agent),
                    "generation": 0,
                    "action": "steps",
                    "values": {"agent": str(agent)},
                }
            )

        relay = cluster.host_relay
        assert (await relay.receive(call("stranger", _SPAWNED)))[0] == 403
        assert (await relay.receive(call("mini", _SPAWNED)))[0] == 403
        directory = canonical_json({"ingress": "stranger"})
        assert (await relay.receive_directory(directory))[0] == 403
        assert (await relay.receive_roster(directory))[0] == 403
        status, body, _ = await relay.receive(call("air", _UNKNOWN))
        assert status == 200 and _JSON.validate_json(body)["status"] == 404
        status, body, _ = await relay.receive(call("air", _SPAWNED))
        assert status == 200 and _JSON.validate_json(body)["status"] == 200
        node = relay.writes.node
        record_host(node.node_database, _SPAWNED, "laptop-air", local_node=node.local_node)
        status, body, _ = await relay.receive(call("air", _SPAWNED))
        assert (status, _JSON.validate_json(body)) == (
            200,
            {
                "status": 404,
                "values": {"error": NOT_HOSTED_HERE, "code": "not_home", "host_node": "laptop-air"},
            },
        )
