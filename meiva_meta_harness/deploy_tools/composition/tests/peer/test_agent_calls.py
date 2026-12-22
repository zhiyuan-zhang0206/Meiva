import asyncio
import json
import os
import sys
from base64 import b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.values import AttachedRunStatus
from base.clock.tests.fakes import system_clock
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from meiva.support.host_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostSDKClient,
    HostSDKError,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation import host_local
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    PeerMessageExchange,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_hosts,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    recorded_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    resolve_target_machine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    NODE_CALLER,
    TurnCancelPort,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    read_delivery_interrupt,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    CROSS_CHILD_ONE as _CHILD_ONE,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    CROSS_CHILD_TWO as _CHILD_TWO,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    CROSS_PARENT_ALIAS as _PARENT_ALIAS,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    PeerNodeFixture,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    two_node_birth_cluster as _two_node_cluster,
)
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication
from meiva_meta_harness.fleet.agents.agent_call_wire import AGENT_CALL, AgentCall
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError


class _AirHostsTarget:
    async def locate(self, agent: UUID) -> AgentHome | None:
        return AgentHome("air") if agent == OTHER_AGENT else None

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == OTHER_AGENT


async def _no_attached_status(_agent: UUID, _authorize: object) -> AttachedRunStatus | None:
    return None


def _learns_no_number(agent: UUID, number: int) -> None:
    raise AssertionError(f"unexpected Agent number {number} for {agent}")


def _sdk_bridge(node: PeerNodeFixture) -> HostExternalMcpBridge:
    db = ensure_host_db(node.home / "state")
    return HostExternalMcpBridge(
        host_db_path=db,
        schedule_engine=recorded_schedule_engine(db, node.home, lambda: node.now_box[0]),
        default_timezone="UTC",
        local_node=node.name,
        darwin=False,
        clock=lambda: node.now_box[0],
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
        hub=EventHub(clock=lambda: node.now_box[0]),
        writes=node.writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        entries={},
        numbers=node.numbers,
        delivery=node.turns,
        projection=ProjectionReader(node.writes, now=lambda: node.now_box[0]),
        attached_run_status=AttachedRunStatusReader(node.writes, lambda _agent: None),
        birth_service=node.birth,
        agent_calls=node.calls,
    )


def _node(path: Path, name: str, target_host: str) -> HostLocalWrites:
    path.mkdir()
    writes = HostLocalWrites(
        HostLocalNode(
            path,
            path / "host.db",
            CLUSTER,
            frozenset({"mini", "air", "laptop-air"}),
            name,
            False,
            2,
            Lock(),
        ),
        lambda caller, agent: caller.value == f"agent:{AGENT}" and agent == OTHER_AGENT,
        _Wake(),
    )
    for agent, host in ((AGENT, "mini"), (OTHER_AGENT, target_host)):
        (path / str(agent)).mkdir()
        if host == name:
            writes.activate(agent)
        record_hosts(path / "host.db", name, (agent, host))
    return writes


def _now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _nonce_factory() -> Callable[[], str]:
    sequence = count()
    return lambda: f"operation-{next(sequence)}"


@asynccontextmanager
async def _wire(
    host: HostLocalWrites,
    turns: TurnCancelPort,
    *,
    lose_ack: bool,
    read_attached_status: Callable[
        [UUID, host_local.HostScopeCheck], Awaitable[AttachedRunStatus | None]
    ] = _no_attached_status,
    http_timeout: float = 3.0,
) -> AsyncGenerator[tuple[PeerMessageExchange, asyncio.Server]]:
    receiver = AgentMessageDelivery(host)

    projection = ProjectionReader(host, now=_now)
    service = AgentPeerCalls(
        host,
        turns,
        _nonce_factory(),
        receiver,
        projection=projection,
        learn_number=_learns_no_number,
        read_attached_status=read_attached_status,
    )
    route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={
            route: agent_message_peer_route(receiver, agent_call=(AGENT_CALL, service.receive))
        },
    )
    address = object_of(server.sockets[0].getsockname)
    match address:
        case (str() as bound, int() as port):
            url = httpx.URL(f"http://{bound}:{port}")
        case _:
            raise AssertionError("fixture server did not bind IPv4")

    async with server, httpx.AsyncClient(timeout=http_timeout, trust_env=False) as http:
        transmission = AgentMessagePeerExchange(http, lambda _node: url)

        async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
            nonlocal lose_ack
            reply = await transmission(packet)
            if lose_ack and isinstance(
                AgentCall.model_validate_json(packet.body).operation, Interrupt
            ):
                lose_ack = False
                raise ConnectionError("fixture lost acknowledgement after commit")
            return reply

        yield exchange, server


def _assert_interrupt_receipt(host: HostLocalWrites, stopped_id: str, message: str) -> None:
    with host.local_turn_transaction(OTHER_AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=10)
        (reason,) = facts
        assert reason.content == message
        assert read_delivery_interrupt(conn, reason.receipt.inbox_id) == (True, stopped_id, None)


@pytest.mark.parametrize("remote", [False, True])
async def test_agent_peer_interrupt_replay_leaves_a_new_harness_turn_running(
    tmp_path: Path, remote: bool
) -> None:
    target_host = "air" if remote else "mini"
    ingress = _node(tmp_path / "source", "mini", target_host)
    host = _node(tmp_path / "target", "air", target_host) if remote else ingress
    session = FixtureSession()
    turns = DeliveryService(
        host, system_clock(), FixtureSessionDriver(session), mint_selection=_nonce_factory()
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(turns.run_inbox(OTHER_AGENT, wake, stop))
    try:
        turns.queue_compact(OTHER_AGENT, "test-open-session")
        assert await asyncio.wait_for(session.started.get(), 3) == "background-first"
        stopped_id = turns.running_turn_id(OTHER_AGENT)
        assert stopped_id is not None and turns.running_inbox(OTHER_AGENT) is None
        async with _wire(host, turns, lose_ack=remote) as (exchange, _server):
            calls = AgentPeerCalls(
                ingress,
                RecordedTurns() if remote else turns,
                _nonce_factory(),
                AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
                exchange,
                learn_number=_learns_no_number,
                read_attached_status=_no_attached_status,
            )
            status = ReadAgentStatus(target=42)
            request = InterruptAgent(
                target=42, message="stop background work", operation_key="same-operation"
            )
            assert await calls.call(AGENT, OTHER_AGENT, status) == AgentStatusRead(
                status="running", working=True, active=True, liveness="working"
            )
            if remote:
                with pytest.raises(ConnectionError, match="lost acknowledgement"):
                    _ = await calls.call(AGENT, OTHER_AGENT, request)
            else:
                assert await calls.call(AGENT, OTHER_AGENT, request) == AgentInterruptResult(
                    interrupted=True
                )
            assert await asyncio.wait_for(session.started.get(), 3) == "background-next"
            next_id = turns.running_turn_id(OTHER_AGENT)
            assert next_id is not None and next_id != stopped_id
            assert await calls.call(AGENT, OTHER_AGENT, request) == AgentInterruptResult(
                interrupted=True
            )
            with pytest.raises(OperationKeyConflictError):
                _ = await calls.call(
                    AGENT,
                    OTHER_AGENT,
                    request.model_copy(update={"message": "other reason"}),
                )
            _assert_interrupt_receipt(host, stopped_id, request.message)
            assert turns.running_turn_id(OTHER_AGENT) == next_id
            assert session.interrupted == ["background-first"]
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(task, 3)


def test_resolve_target_machine_aliases_and_refusals() -> None:
    peers = frozenset({"office-air", "office-mini", "laptop-air"})
    assert resolve_target_machine(None, local_node="main-mini", peer_nodes=peers) == "main-mini"
    assert resolve_target_machine("mac-mini", local_node="main-mini", peer_nodes=peers) == "main-mini"
    assert (
        resolve_target_machine("office_air", local_node="main-mini", peer_nodes=peers)
        == "office-air"
    )
    assert (
        resolve_target_machine("Company Mini", local_node="main-mini", peer_nodes=peers)
        == "office-mini"
    )
    assert (
        resolve_target_machine("macbookair", local_node="main-mini", peer_nodes=peers)
        == "laptop-air"
    )
    with pytest.raises(ValueError, match="blank"):
        _ = resolve_target_machine("   ", local_node="main-mini", peer_nodes=peers)
    with pytest.raises(ValueError, match="Unknown target machine"):
        _ = resolve_target_machine("unknown-machine", local_node="main-mini", peer_nodes=peers)


async def test_cross_machine_spawn_creates_a_distinct_child_per_call(tmp_path: Path) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        request = SpawnAgent(
            prompt="Run remote checks",
            label="Remote Worker",
            harness=Harness.CLAUDE_CODE,
            model="child-model",
            machine="air",
            display_to_user=False,
        )
        first = await mini.calls.spawn_remote(AGENT, _PARENT_ALIAS, "air", request)
        second = await mini.calls.spawn_remote(AGENT, _PARENT_ALIAS, "air", request)
        assert first > 1000 and second > 1000 and first != second
        assert mini.numbers.agent(first) == _CHILD_ONE
        assert air.numbers.agent(first) == _CHILD_ONE
        assert mini.numbers.agent(second) == _CHILD_TWO
        assert air.numbers.agent(second) == _CHILD_TWO
        assert air.numbers.agent(_PARENT_ALIAS) == AGENT
        for child in (_CHILD_ONE, _CHILD_TWO):
            with air.writes.local_turn_transaction(child, write=False) as (conn, _state):
                facts = read_inbound_facts(conn, child, after_id=0, limit=10)
            assert [f.content for f in facts] == ["Run remote checks"]
            assert facts[0].receipt.principal.value == f"agent:{AGENT}"


async def test_a_remote_spawn_is_checked_once_on_its_target_for_the_parents_harness(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    checked: list[tuple[Harness, str, str | None]] = []

    async def refuse(harness: Harness, model: str, effort: str | None) -> tuple[str, str | None]:
        checked.append((harness, model, effort))
        raise ValueError(f"{harness.value} on machine air does not offer model {model!r}.")

    async with (
        _two_node_cluster(tmp_path, air_checks=refuse) as (mini, air),
        AsyncExitStack() as stack,
    ):
        before = set(air.active)
        # Air does not run the parent, so only mini can tell which harness it is on by now.
        mini.roster[AGENT] = Harness.CODEX
        sdk_server = HostSDKServer(
            host_sdk_socket_path(mini.home, stack),
            Path(sys.executable),
            os.getppid(),
            mini.writes,
            mini.delivery,
        )
        sdk_server.register_managed_births(mini.birth)
        sdk_server.register_external_bridge(_sdk_bridge(mini))
        sdk = await stack.enter_async_context(serve_host_sdk(sdk_server, euid=os.geteuid()))
        request = SpawnAgent(label="Remote Worker", model="typo", machine="air")
        with (
            sdk.register_harness_process(AGENT, mini.home, os.getpid()),
            pytest.raises(HostSDKError) as refused,
        ):
            _ = await asyncio.to_thread(HostSDKClient(sdk.path).spawn, request)
        reason = "air refused the spawn: codex on machine air does not offer model 'typo'."
        assert str(refused.value) == reason
        assert checked == [(Harness.CODEX, "typo", None)]
        assert set(air.active) == before
        logged = [record.getMessage() for record in caplog.records]
        assert f"Host SDK spawn of 'Remote Worker' refused (reason=invalid_request): {reason}" in (
            logged
        )
        assert any(line.startswith("Spawn for another machine refused: codex") for line in logged)


_EXTERNAL_SPAWNER = UUID("0190a000-0000-7000-8000-000000000998")


def _publish_reply(writes: HostLocalWrites, agent: UUID, text: str) -> None:
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = append_inline_publication(conn, "fixture:reply", text, created_at=_now())


async def test_a_node_call_reaches_a_remote_agent_without_borrowing_a_local_one(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        request = SpawnAgent(
            prompt="External task",
            label="External Worker",
            harness=Harness.CLAUDE_CODE,
            model="child-model",
            machine="air",
        )
        alias, first = await mini.calls.spawn_remote_external(_EXTERNAL_SPAWNER, "air", request)
        duplicate, second = await mini.calls.spawn_remote_external(
            _EXTERNAL_SPAWNER, "air", request
        )
        assert duplicate != alias and (first, second) == (_CHILD_ONE, _CHILD_TWO)
        assert air.numbers.agent(alias) == _CHILD_ONE
        assert air.numbers.agent(duplicate) == _CHILD_TWO
        for child in (_CHILD_ONE, _CHILD_TWO):
            with air.writes.local_turn_transaction(child, write=False) as (conn, _state):
                facts = read_inbound_facts(conn, child, after_id=0, limit=10)
            assert [(f.content, f.receipt.principal) for f in facts] == [
                ("External task", OriginPrincipal(f"agent:{_EXTERNAL_SPAWNER}"))
            ]
        status = ReadAgentStatus(target=alias)
        assert await mini.calls.call(NODE_CALLER, _CHILD_ONE, status) == AgentStatusRead(
            status="idling", working=False, active=False, liveness="idle"
        )
        _publish_reply(air.writes, _CHILD_ONE, "reply:External task")
        assert await mini.calls.call(
            NODE_CALLER, _CHILD_ONE, ReadAgentLastMessage(target=alias)
        ) == AgentLastMessageRead(text="reply:External task")
        interrupt = InterruptAgent(target=alias, message="stop", operation_key="node-int-1")
        assert await mini.calls.call(NODE_CALLER, _CHILD_ONE, interrupt) == AgentInterruptResult(
            interrupted=False
        )
        with air.writes.local_turn_transaction(_CHILD_ONE, write=False) as (conn, _):
            facts = read_inbound_facts(conn, _CHILD_ONE, after_id=0, limit=10)
            reason = facts[-1]
            assert (reason.content, reason.receipt.principal) == ("stop", EXTERNAL_MCP_PRINCIPAL)
            assert read_delivery_interrupt(conn, reason.receipt.inbox_id) == (True, None, None)


async def test_cross_machine_spawn_bidirectional_messaging(tmp_path: Path) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        alias = await mini.calls.spawn_remote(
            AGENT,
            _PARENT_ALIAS,
            "air",
            SpawnAgent(
                prompt="Initial task",
                label="Child Worker",
                harness=Harness.CLAUDE_CODE,
                model="child-model",
                machine="air",
            ),
        )
        assert await mini.calls.call(
            AGENT, _CHILD_ONE, ReadAgentStatus(target=alias)
        ) == AgentStatusRead(status="idling", working=False, active=False, liveness="idle")
        _publish_reply(air.writes, _CHILD_ONE, "reply:Initial task")
        assert await mini.calls.call(
            AGENT, _CHILD_ONE, ReadAgentLastMessage(target=alias)
        ) == AgentLastMessageRead(text="reply:Initial task")
        assert mini.calls.exchange is not None and air.calls.exchange is not None
        _ = await mini.delivery.send(
            AGENT,
            _CHILD_ONE,
            OperationKey("parent-to-child-1"),
            "Ping from mini",
            kind=InboxKind.PEER,
        )
        _ = await air.delivery.send(
            _CHILD_ONE,
            AGENT,
            OperationKey("child-to-parent-1"),
            "Report from air",
            kind=InboxKind.PEER,
        )
        with mini.writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
            parent_facts = read_inbound_facts(conn, AGENT, after_id=0, limit=10)
        assert [f.content for f in parent_facts] == ["Report from air"]
        assert parent_facts[0].receipt.principal.value == f"agent:{_CHILD_ONE}"


async def test_cross_machine_user_relay_rolls_up_remote_hidden_worker(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        alias = await mini.calls.spawn_remote(
            AGENT,
            _PARENT_ALIAS,
            "air",
            SpawnAgent(
                prompt="Remote hidden task",
                label="Air Worker",
                harness=Harness.CLAUDE_CODE,
                model="child-model",
                machine="air",
                display_to_user=False,
            ),
        )

        async def unused(*_args: object) -> tuple[int, bytes, str]:
            raise AssertionError("Live roster must use the read-only activity path")

        exchange = mini.calls.exchange
        assert isinstance(exchange, AgentMessagePeerExchange)
        relay = UserRelay(
            HostLocalAPI(
                writes=mini.writes,
                apply=unused,
                local_agents=lambda: (AGENT,),
                activity=mini.activity.read,
                local_children=mini.activity.children,
            ),
            exchange=exchange,
            peer_nodes=frozenset({"air"}),
        )

        async def parent_row() -> dict[str, object]:
            status, body, _ = await relay.live_roster(b"{}")
            assert status == 200
            payload = TypeAdapter(dict[str, object]).validate_json(body)
            rows = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
            assert len(rows) == 1
            return rows[0]

        assert (await parent_row()).get("active_workers_count", 0) == 0
        air.turns.active_turns[_CHILD_ONE] = "active-child"
        active_row = await parent_row()
        assert active_row["active_workers_count"] == 1
        subagents = TypeAdapter(list[dict[str, object]]).validate_python(active_row["subagents"])
        assert len(subagents) == 1
        assert subagents[0]["agent"] == str(_CHILD_ONE)
        assert subagents[0]["alias"] == str(alias)
        assert subagents[0]["node"] == "air"
        assert subagents[0]["status"] == "running"
        air.turns.active_turns.clear()
        assert (await parent_row()).get("active_workers_count", 0) == 0


async def test_host_sdk_enforces_local_and_target_permits_and_unknown_machine(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air), AsyncExitStack() as stack:
        sdk_server = HostSDKServer(
            host_sdk_socket_path(mini.home, stack),
            Path(sys.executable),
            os.getppid(),
            mini.writes,
            mini.delivery,
        )
        sdk_server.register_managed_births(mini.birth)
        sdk_server.register_external_bridge(_sdk_bridge(mini))
        sdk = await stack.enter_async_context(serve_host_sdk(sdk_server, euid=os.geteuid()))
        client = HostSDKClient(sdk.path)
        with sdk.register_harness_process(AGENT, mini.home, os.getpid()):
            with pytest.raises(HostSDKError, match="Unknown target machine: 'no-such-machine'"):
                _ = await asyncio.to_thread(
                    client.spawn,
                    SpawnAgent(
                        model="child-model", label="Child Worker", machine="no-such-machine"
                    ),
                )
            mini.now_box[0] = mini.now_box[0] + timedelta(days=5)
            air.now_box[0] = air.now_box[0] + timedelta(days=5)
            alias = await asyncio.to_thread(
                client.spawn,
                SpawnAgent(
                    model="child-model",
                    label="Child Worker",
                    machine="AIR",
                    prompt="Hello via SDK",
                ),
            )
            assert alias > 1000 and _CHILD_ONE in air.active


def _raw(packet: AgentMessagePacket) -> bytes:
    return json.dumps(
        {
            "sender": packet.sender,
            "audience": packet.audience,
            "agent": str(packet.agent),
            "action": packet.action,
            "body": b64encode(packet.body).decode("ascii"),
        }
    ).encode()


class _MovingLocator:
    """The directory's answer is stale until a refresh: first `laptop-air`, then `air`."""

    def __init__(self) -> None:
        self.homes = ["laptop-air", "air"]
        self.refreshed = 0

    async def locate(self, agent: UUID) -> AgentHome | None:
        if agent != OTHER_AGENT:
            return None
        home = self.homes[self.refreshed]
        self.refreshed += 1
        return AgentHome(home)


async def test_agent_call_names_its_home(
    tmp_path: Path,
) -> None:
    host = _node(tmp_path / "air", "air", "air")
    service = AgentPeerCalls(
        host,
        RecordedTurns(),
        _nonce_factory(),
        AgentMessageDelivery(host),
        projection=ProjectionReader(host, now=_now),
        learn_number=_learns_no_number,
        read_attached_status=_no_attached_status,
    )
    handler = agent_message_peer_route(
        AgentMessageDelivery(host), agent_call=(AGENT_CALL, service.receive)
    )
    nonces = count()

    async def post(**fields: object) -> tuple[int, bytes]:
        call = {"target": str(OTHER_AGENT), "nonce": f"nonce-{next(nonces)}", **fields}
        packet = AgentMessagePacket("mini", "air", AGENT, AGENT_CALL, json.dumps(call).encode())
        status, body, _ = await handler(_raw(packet))
        return status, body

    snapshot = {"action": "snapshot"}
    assert (await post(operation=snapshot))[0] == 200
    record_host(tmp_path / "air" / "host.db", OTHER_AGENT, "laptop-air", local_node="air")
    assert await post(operation=snapshot) == (421, b'{"code":"not_home","host_node":"laptop-air"}')


async def test_a_not_home_answer_refreshes_the_directory_once(tmp_path: Path) -> None:
    ingress = _node(tmp_path / "mini", "mini", "air")
    host = _node(tmp_path / "air", "air", "air")
    turns = RecordedTurns()
    locator = _MovingLocator()
    addressed: list[str] = []
    async with _wire(host, turns, lose_ack=False) as (forward, _server):

        async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
            addressed.append(packet.audience)
            if packet.audience == "laptop-air":
                raise PeerHTTPStatusError(421, b'{"code":"not_home","host_node":"laptop-air"}')
            return await forward(packet)

        calls = AgentPeerCalls(
            ingress,
            RecordedTurns(),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=locator),
            exchange,
            projection=ProjectionReader(ingress, now=_now),
            learn_number=_learns_no_number,
            read_attached_status=_no_attached_status,
        )
        status = ReadAgentStatus(target=42)
        assert await calls.call(AGENT, OTHER_AGENT, status) == AgentStatusRead(
            status="idling", working=False, active=False, liveness="idle"
        )
    assert (addressed, locator.refreshed) == (["laptop-air", "air"], 2)
