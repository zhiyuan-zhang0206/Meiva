"""User relay without per-Agent grants: discovery, refusal and the 404 boundary."""

import hashlib
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveUserAgent
from base.api_contracts.conversation.user_delivery import StepItemIn
from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.idempotency import USER_SEND_OPERATION_PREFIX
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    HostDirectorySnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import (
    live_operations,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import (
    drop_hosted,
    record_hosted,
)
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.server import local_route_caller
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.domain.to_user.steps.host_store import write_agent_steps
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import (
    USER_DIRECTORY_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    UserReply,
)
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

_NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
_SPAWNED = UUID("0190a000-0000-7000-8000-000000011614")
_UNKNOWN = UUID("0190a000-0000-7000-8000-000000099999")
_SEND_ID = UUID("00000000-0000-4000-9000-00000000f01c")
_JSON = TypeAdapter(dict[str, object])
_GATEWAY = "g" * 40


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _node(home: Path, name: str) -> HostLocalWrites:
    home.mkdir(parents=True)
    record_hosted(home / "host.db")
    return HostLocalWrites(
        HostLocalNode(
            home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), name, False, 2, Lock()
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )


def _routes(writes: HostLocalWrites, harnesses: dict[UUID, Harness]) -> LocalRoutes:
    return LocalRoutes(
        writes,
        RecordedTurns(),
        harnesses,
        OriginPrincipal(f"user:{writes.node.cluster_id}"),
        projection=ProjectionReader(writes, now=lambda: _NOW),
        steps=HostSteps(writes, lambda: _NOW),
    )


def _relay(
    writes: HostLocalWrites,
    routes: LocalRoutes,
    hosted: list[UUID],
    exchange: AgentMessagePeerExchange | None,
    peers: frozenset[str] = frozenset(),
) -> UserRelay:
    harnesses = dict.fromkeys(hosted, Harness.CLAUDE_CODE)
    activity = UserActivity(
        writes,
        harnesses,
        lambda _agent: None,
        background(),
        {},
        {},
        lambda _agents: {},
        running_turn_id=lambda _agent: None,
    )
    return UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=routes.apply_user,
            local_agents=lambda: tuple(hosted),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
            agent_rows=routes.read_agent_rows,
        ),
        exchange=exchange,
        peer_nodes=peers,
    )


@dataclass
class _Cluster:
    """Host B (`mini`) owns Agents; host A (`air`) serves the frontend and knows none of them."""

    home: Path
    host: HostLocalWrites
    host_routes: LocalRoutes
    host_relay: UserRelay
    hosted: list[UUID]
    harnesses: dict[UUID, Harness]
    gateway: httpx.AsyncClient
    offline: set[str] = field(default_factory=set[str])

    def spawn(self, agent: UUID) -> None:
        (self.home / str(agent)).mkdir()
        self.host.activate(agent)
        record_hosted(self.host.node.host_db, agent)
        self.harnesses[agent] = Harness.CLAUDE_CODE
        with self.host.local_turn_transaction(agent, write=True) as (conn, _):
            _ = write_agent_steps(
                conn,
                [StepItemIn(title="Spawned", status="done")],
                goal="Spawn and verify the agent",
                now=_NOW,
            )
        self.hosted.append(agent)


@asynccontextmanager
async def _cluster(tmp_path: Path) -> AsyncGenerator[_Cluster]:
    host = _node(tmp_path / "mini", "mini")
    harnesses: dict[UUID, Harness] = {}
    host_routes = _routes(host, harnesses)
    hosted: list[UUID] = []
    host_relay = _relay(host, host_routes, hosted, None)
    handlers = {
        USER_PEER_PATH: host_relay.receive,
        USER_DIRECTORY_PATH: host_relay.receive_directory,
        USER_ROSTER_PATH: host_relay.receive_roster,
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
        app = build_browser_fastapi_app(
            local_route_caller(local_user_routes(ingress_routes, None, ingress_relay)),
            gateway_token_digest=hashlib.sha256(_GATEWAY.encode("ascii")).hexdigest(),
            monotonic=lambda: 100.0,
            wall_clock=_NOW.timestamp,
            mint_session=lambda: "s" * 40,
            session_db_path=tmp_path / "sessions.sqlite3",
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
        steps = f"/api/agents/{_SPAWNED}/steps"
        assert (await cluster.gateway.get(steps)).status_code == 404

        cluster.spawn(_SPAWNED)
        read = await cluster.gateway.get(steps)
        assert read.status_code == 200, read.text
        assert '"Spawned"' in read.text

        sent = await cluster.gateway.post(
            f"/api/agents/{_SPAWNED}/inbox",
            json={"operation_key": f"{USER_SEND_OPERATION_PREFIX}{_SEND_ID}", "content": "hi"},
        )
        assert sent.status_code == 200, sent.text
        assert _JSON.validate_json(sent.content)["inserted"] is True


async def test_an_agent_its_host_did_not_start_answers_with_that_reason(tmp_path: Path) -> None:
    async with _cluster(tmp_path) as cluster:
        cluster.spawn(_SPAWNED)
        cluster.hosted.remove(_SPAWNED)

        read = await cluster.gateway.get(f"/api/agents/{_SPAWNED}/steps")

        assert (read.status_code, _JSON.validate_json(read.content)["error"]) == (
            503,
            f"agent {_SPAWNED} is on Host mini, which has not started it",
        )


async def test_unknown_agent_is_404_only_when_every_peer_answered(tmp_path: Path) -> None:
    async with _cluster(tmp_path) as cluster:
        cluster.spawn(_SPAWNED)
        unknown = f"/api/agents/{_UNKNOWN}/steps"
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
        node = relay.local.writes.node
        drop_hosted(node.host_db, _SPAWNED)
        status, body, _ = await relay.receive(call("air", _SPAWNED))
        assert (status, _JSON.validate_json(body)) == (
            200,
            {
                "status": 404,
                "values": {"error": "agent is not hosted on this node"},
                "not_hosted": True,
            },
        )


async def test_user_peer_preserves_every_wrapped_handler_status(tmp_path: Path) -> None:
    host = _node(tmp_path / "mini", "mini")
    (tmp_path / "mini" / str(_SPAWNED)).mkdir()
    host.activate(_SPAWNED)
    record_hosted(host.node.host_db, _SPAWNED)
    routes = _routes(host, {_SPAWNED: Harness.CLAUDE_CODE})
    base_relay = _relay(host, routes, [_SPAWNED], None)
    call = canonical_json(
        {"ingress": "air", "agent": str(_SPAWNED), "action": "steps", "values": {}}
    )
    for handler_status in (200, 400, 403, 404, 409, 413, 500, 503):

        async def apply(
            _action: object,
            _agent: object,
            _raw: bytes,
            status: int = handler_status,
        ) -> tuple[int, bytes, str]:
            return status, canonical_json({"handler_status": status}), "application/json"

        relay = replace(base_relay, local=replace(base_relay.local, apply=apply))
        status, body, _ = await relay.receive(call)
        assert status == 200
        assert _JSON.validate_json(body) == {
            "status": handler_status,
            "values": {"handler_status": handler_status},
        }


@dataclass
class _Scenario:
    kind: str = ""


async def test_user_relay_forward_preserves_statuses_and_sends_once(
    tmp_path: Path,
) -> None:
    writes = _node(tmp_path / "air", "air")
    routes = _routes(writes, {})
    scenario = _Scenario()
    directory_requests = 0
    peer_requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal directory_requests, peer_requests
        if request.url.path == USER_DIRECTORY_PATH:
            directory_requests += 1
            reply = HostDirectorySnapshot(
                node="mini",
                agents=(
                    RosterAgent(
                        agent=_SPAWNED,
                        node="mini",
                        harness="claude_code",
                        display_to_user=True,
                        label=None,
                        alias=None,
                        last_active_at=None,
                    ),
                ),
            )
            return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))
        assert request.url.path == USER_PEER_PATH
        peer_requests += 1
        kind = scenario.kind
        if kind == "wrapped":
            reply = UserReply(status=413, values={"error": "too big"})
            return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))
        if kind == "http":
            body = PeerErrorReply(error="peer too big").model_dump_json().encode()
            return httpx.Response(413, stream=httpx.ByteStream(body))
        if kind == "not_here":
            reply = UserReply(status=404, values={"error": "agent is not hosted on this node"})
            return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))
        raise AssertionError(f"unexpected scenario {kind!r}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        exchange = AgentMessagePeerExchange(client, lambda _node: httpx.URL("http://mini.ts.net"))

        relay = _relay(writes, routes, [], exchange, frozenset({"mini"}))

        async def run(kind: str) -> tuple[int, dict[str, object], int, int]:
            scenario.kind = kind
            directory_before, peer_before = directory_requests, peer_requests
            answer = await relay.forward("steps", _SPAWNED, b"{}")
            assert answer is not None
            status, body, _ = answer
            return (
                status,
                _JSON.validate_json(body),
                directory_requests - directory_before,
                peer_requests - peer_before,
            )

        assert await run("wrapped") == (413, {"error": "too big"}, 1, 1)
        assert await run("http") == (413, {"error": "peer too big"}, 1, 1)
        assert await run("not_here") == (
            404,
            {"error": "agent is not hosted on this node"},
            1,
            1,
        )


async def test_a_listed_agent_is_called_on_its_host_and_others_are_asked_only_after_it_refuses(
    tmp_path: Path,
) -> None:
    writes = _node(tmp_path / "air", "air")
    owner = "mini"
    answer = UserReply(status=200, values={})
    offline: set[str] = set()
    asked: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        node, path = request.url.host, request.url.path
        asked.append((node, path))
        if node in offline:
            raise httpx.ConnectError("peer offline", request=request)
        owned = node == owner
        if path == USER_ROSTER_PATH:
            row = LiveUserAgent(
                agent=_SPAWNED,
                harness=Harness.CLAUDE_CODE,
                node=node,
                capabilities=live_operations(),
                liveness="idle",
            )
            agents = (row,) if owned else ()
            reply = LocalRosterSnapshot(node=node, agents=agents, parents={}, workers=())
        elif path == USER_DIRECTORY_PATH:
            found = RosterAgent(
                agent=_SPAWNED,
                node=node,
                harness="claude_code",
                display_to_user=True,
                label=None,
                alias=None,
                last_active_at=None,
            )
            reply = HostDirectorySnapshot(node=node, agents=(found,) if owned else ())
        elif owned:
            reply = answer
        else:
            refusal: dict[str, JsonValue] = {"error": "agent is not hosted on this node"}
            reply = UserReply(status=404, values=refusal, not_hosted=True)
        return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"https://{node}"))
        relay = _relay(writes, _routes(writes, {}), [], exchange, frozenset({"mini", "other"}))

        async def send() -> tuple[int, list[str], int]:
            """The status, the Hosts that got the call, and how many were asked for the Agent."""
            asked.clear()
            response = await relay.forward("steps", _SPAWNED, b"{}")
            assert response is not None
            calls = [node for node, path in asked if path == USER_PEER_PATH]
            return response[0], calls, len(asked) - len(calls)

        _ = await relay.live_roster(b"{}")
        assert await send() == (200, ["mini"], 0)
        # The owner's own 404 is an answer, not "not here": the call is never made twice.
        answer = UserReply(status=404, values={"error": "agent is not hosted on this node"})
        assert await send() == (404, ["mini"], 0)

        answer, owner = UserReply(status=200, values={}), "other"
        status, calls, lookups = await send()
        assert (status, calls) == (200, ["mini", "other"]) and lookups

        owner = "mini"
        offline.add("mini")
        assert await send() == (503, ["mini"], 0)
        # A silent Host's rows stop saying where to send.
        _ = await relay.live_roster(b"{}")
        offline.clear()
        status, calls, lookups = await send()
        assert (status, calls) == (200, ["mini"]) and lookups
