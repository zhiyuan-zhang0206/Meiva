import asyncio
import json
import os
import sqlite3
import sys
from base64 import b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.host_sdk import (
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
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_hosts
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    PeerMessageExchange,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import AgentMessagePacket
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_call_wire import (
    AGENT_CALL,
    AgentCall,
    Interrupt,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    NODE_CALLER,
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.provider_settings import (
    resolve_target_machine,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.external_mcp import EventHub

from ..birth_fixture import (
    CROSS_CHILD_ONE as _CHILD_ONE,
)
from ..birth_fixture import (
    CROSS_PARENT_ALIAS as _PARENT_ALIAS,
)
from ..birth_fixture import (
    PeerNodeFixture,
)
from ..birth_fixture import (
    two_node_birth_cluster as _two_node_cluster,
)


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


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


async def _unavailable_cascade(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


def _sdk_bridge(node: PeerNodeFixture, aliases: LegacyAgentAliases) -> HostExternalMcpBridge:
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
        aliases=aliases,
        turns=node.turns,
        projection=ProjectionReader(node.writes, now=lambda: node.now_box[0]),
        attached_run_status=AttachedRunStatusReader(node.writes, _unavailable_cascade),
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


def _submit(writes: HostLocalWrites, key: str) -> None:
    _ = writes.accept(
        InboundRequest(
            OTHER_AGENT,
            OriginPrincipal(f"agent:{AGENT}"),
            OperationKey(key),
            "chat",
            key,
        )
    )


async def _unexpected(_turn: HostTurnInput) -> HostTurnResult:
    raise AssertionError("the source must not execute a target turn")


@asynccontextmanager
async def _wire(
    host: HostLocalWrites,
    turns: HostTurnExecutor,
    *,
    lose_ack: bool,
    read_attached_status: Callable[
        [UUID, HostScopeCheck], Awaitable[AttachedRunStatus | None]
    ] = _no_attached_status,
    http_timeout: float = 3.0,
) -> AsyncGenerator[tuple[PeerMessageExchange, asyncio.Server]]:
    receiver = AgentMessageDelivery(host)

    class _Evidence:
        def read_reply(self, query: ProjectedTurnQuery) -> str | None:
            turn = query.turn  # type: ignore[attr-defined]
            return "verified " + turn.result.provider_turn_id

        def read_work(
            self, query: ProjectedTurnQuery
        ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
            del query
            return None

        def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
            return None

    projection = ProjectionReader(
        host,
        evidence=lambda _agent, _conn: _Evidence(),
        now=_now,
    )
    service = AgentPeerCalls(
        host,
        turns,
        _nonce_factory(),
        receiver,
        projection=projection,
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


def require_claim(_conn: Connection) -> None:
    return None


async def _check_replay(
    host: HostLocalWrites,
    turns: HostTurnExecutor,
    calls: AgentPeerCalls,
    entered: asyncio.Queue[str],
    finish: asyncio.Event,
    request: InterruptAgent,
) -> None:
    next_turn = asyncio.create_task(turns.run_next(OTHER_AGENT))
    assert await asyncio.wait_for(entered.get(), 3) == "next"
    assert await calls.call(AGENT, OTHER_AGENT, request, require_claim) == AgentInterruptResult(
        interrupted=True
    )
    with pytest.raises(OperationKeyConflictError):
        _ = await calls.call(
            AGENT,
            OTHER_AGENT,
            request.model_copy(update={"message": "other reason"}),
            require_claim,
        )
    with pytest.raises(OperationKeyConflictError):
        _ = await calls.call(AGENT, AGENT, request, require_claim)
    finish.set()
    completed = await asyncio.wait_for(next_turn, 3)
    assert completed is not None and not completed.cancel_requested
    idle = InterruptAgent(target=42, message="now idle", operation_key="different-operation")
    assert await calls.call(AGENT, OTHER_AGENT, idle, require_claim) == AgentInterruptResult(
        interrupted=False
    )
    assert await calls.call(AGENT, OTHER_AGENT, idle, require_claim) == AgentInterruptResult(
        interrupted=False
    )
    with host.local_turn_transaction(OTHER_AGENT, write=False) as (conn, _state):
        facts = read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=20)
    assert [fact.content for fact in facts] == ["first", "next", "stop this work", "now idle"]


@pytest.mark.parametrize("remote", [False, True])
async def test_agent_peer_reads_and_interrupt_replay_leave_the_next_turn_running(
    tmp_path: Path, remote: bool
) -> None:
    target_host = "air" if remote else "mini"
    ingress = _node(tmp_path / "source", "mini", target_host)
    host = _node(tmp_path / "target", "air", target_host) if remote else ingress
    entered: asyncio.Queue[str] = asyncio.Queue()
    finish = asyncio.Event()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        text = turn.inbound.content
        entered.put_nowait(text)
        try:
            _ = await finish.wait()
        except asyncio.CancelledError:
            assert text == "first"
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id=text,
            evidence_ref="sealed:" + text,
            reply_ref="reply:" + text,
        )

    async def resolve(_agent: UUID, result: HostTurnResult) -> str:
        return "verified " + result.provider_turn_id

    class _Evidence:
        def read_reply(self, query: ProjectedTurnQuery) -> str | None:
            turn = query.turn  # type: ignore[attr-defined]
            return "verified " + turn.result.provider_turn_id

        def read_work(
            self, query: ProjectedTurnQuery
        ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
            del query
            return None

        def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
            return None

    turns = HostTurnExecutor(host, execute, _now, resolve_reply=resolve)
    ingress_projection = ProjectionReader(
        ingress, evidence=lambda _agent, _conn: _Evidence(), now=_now
    )
    async with _wire(host, turns, lose_ack=remote) as (exchange, server):
        calls = AgentPeerCalls(
            ingress,
            turns if not remote else HostTurnExecutor(ingress, _unexpected, _now),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
            exchange,
            read_attached_status=_no_attached_status,
            projection=ingress_projection,
        )
        status = ReadAgentStatus(target=42)
        last = ReadAgentLastMessage(target=42)
        request = InterruptAgent(
            target=42, message="stop this work", operation_key="same-operation"
        )
        assert await calls.call(AGENT, OTHER_AGENT, status, require_claim) == AgentStatusRead(
            status="idling"
        )
        assert await calls.call(AGENT, OTHER_AGENT, last, require_claim) == AgentLastMessageRead(
            text=None
        )
        _submit(host, "first")
        _submit(host, "next")
        first = asyncio.create_task(turns.run_next(OTHER_AGENT))
        assert await asyncio.wait_for(entered.get(), 3) == "first"
        assert await calls.call(AGENT, OTHER_AGENT, status, require_claim) == AgentStatusRead(
            status="running"
        )
        if remote:
            with pytest.raises(ConnectionError, match="lost acknowledgement"):
                _ = await calls.call(AGENT, OTHER_AGENT, request, require_claim)
        else:
            assert await calls.call(
                AGENT, OTHER_AGENT, request, require_claim
            ) == AgentInterruptResult(interrupted=True)
        completed = await asyncio.wait_for(first, 3)
        assert completed is not None and completed.cancel_requested
        assert await calls.call(AGENT, OTHER_AGENT, last, require_claim) == AgentLastMessageRead(
            text="verified first"
        )
        await _check_replay(host, turns, calls, entered, finish, request)
        if remote:
            server.close()
            await server.wait_closed()
            with pytest.raises(ConnectionError):
                _ = await calls.call(AGENT, OTHER_AGENT, status, require_claim)
            with pytest.raises(ConnectionError):
                _ = await calls.call(AGENT, OTHER_AGENT, last, require_claim)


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


async def test_cross_machine_fork_refused_cleanly(tmp_path: Path) -> None:
    child_script = Path(__file__).parent.parent / "sdk_tool_child.py"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(child_script),
        str(tmp_path / "unused.sock"),
        str(AGENT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(b"spawn-cross-fork\n"), timeout=10)
    assert proc.returncode == 0
    assert "fresh Agent" in stdout.decode()


async def test_cross_machine_spawn_idempotency_and_conflict(tmp_path: Path) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        request = SpawnAgent(
            prompt="Run remote checks",
            label="Remote Worker",
            operation_key="w5-spawn-1",
            model="child-model",
            machine="air",
            display_to_user=False,
        )
        alias = await mini.calls.spawn_remote(AGENT, _PARENT_ALIAS, "air", request, require_claim)
        assert alias > 1000
        assert mini.birth.lookup(alias) == _CHILD_ONE
        assert air.birth.lookup(alias) == _CHILD_ONE
        assert air.birth.lookup(_PARENT_ALIAS) == AGENT
        assert (
            await mini.calls.spawn_remote(AGENT, _PARENT_ALIAS, "air", request, require_claim)
            == alias
        )
        with pytest.raises(OperationKeyConflictError):
            _ = await mini.calls.spawn_remote(
                AGENT,
                _PARENT_ALIAS,
                "air",
                request.model_copy(update={"prompt": "Different prompt"}),
                require_claim,
            )
        with air.writes.local_turn_transaction(_CHILD_ONE, write=False) as (conn, _state):
            facts = read_inbound_facts(conn, _CHILD_ONE, after_id=0, limit=10)
        assert [f.content for f in facts] == ["Run remote checks"]
        assert facts[0].receipt.principal.value == f"agent:{AGENT}"


_EXTERNAL_SPAWNER = UUID("0190a000-0000-7000-8000-000000000998")


def _has_interrupt_intents(database: Path) -> bool:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as conn:
        found = object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'host_interrupt_intents'"
            ).fetchone
        )
    return found is not None


async def test_a_node_call_reaches_a_remote_agent_without_borrowing_a_local_one(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        air.known.add(EXTERNAL_MCP_PRINCIPAL)
        request = SpawnAgent(
            prompt="External task", operation_key="node-spawn-1", model="child-model", machine="air"
        )
        alias = await mini.calls.spawn_remote_external(_EXTERNAL_SPAWNER, "air", request)
        assert air.birth.lookup(alias) == _CHILD_ONE
        assert await mini.calls.spawn_remote_external(_EXTERNAL_SPAWNER, "air", request) == alias
        with air.writes.local_turn_transaction(_CHILD_ONE, write=False) as (conn, _state):
            facts = read_inbound_facts(conn, _CHILD_ONE, after_id=0, limit=10)
        assert [(f.content, f.receipt.principal) for f in facts] == [
            ("External task", EXTERNAL_MCP_PRINCIPAL)
        ]
        status = ReadAgentStatus(target=alias)
        assert await mini.calls.call(NODE_CALLER, _CHILD_ONE, status) == AgentStatusRead(
            status="idling"
        )
        assert await air.turns.run_next(_CHILD_ONE) is not None
        assert await mini.calls.call(
            NODE_CALLER, _CHILD_ONE, ReadAgentLastMessage(target=alias)
        ) == AgentLastMessageRead(text="reply:External task")
        interrupt = InterruptAgent(target=alias, message="stop", operation_key="node-int-1")
        assert await mini.calls.call(NODE_CALLER, _CHILD_ONE, interrupt) == AgentInterruptResult(
            interrupted=False
        )
        # The interruption intent is the node's own: it lives in host.db, in no Agent's agent.db.
        node = mini.writes.node
        assert _has_interrupt_intents(node.host_db)
        assert not _has_interrupt_intents(node.agent_state_dir / str(AGENT) / "agent.db")


async def test_cross_machine_spawn_bidirectional_messaging(tmp_path: Path) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air):
        alias = await mini.calls.spawn_remote(
            AGENT,
            _PARENT_ALIAS,
            "air",
            SpawnAgent(
                prompt="Initial task",
                operation_key="w5-bidir-1",
                model="child-model",
                machine="air",
            ),
            require_claim,
        )
        assert await mini.calls.call(
            AGENT, _CHILD_ONE, ReadAgentStatus(target=alias), require_claim
        ) == AgentStatusRead(status="idling")
        assert await air.turns.run_next(_CHILD_ONE) is not None
        assert await mini.calls.call(
            AGENT, _CHILD_ONE, ReadAgentLastMessage(target=alias), require_claim
        ) == AgentLastMessageRead(text="reply:Initial task")
        assert mini.calls.exchange is not None and air.calls.exchange is not None
        _ = mini.delivery.enqueue(
            AGENT, _CHILD_ONE, OperationKey("parent-to-child-1"), "Ping from mini", kind="chat"
        )
        assert await mini.delivery.dispatch_pending(AGENT, mini.calls.exchange) == 1
        _ = air.delivery.enqueue(
            _CHILD_ONE, AGENT, OperationKey("child-to-parent-1"), "Report from air", kind="chat"
        )
        assert await air.delivery.dispatch_pending(_CHILD_ONE, air.calls.exchange) == 1
        with mini.writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
            parent_facts = read_inbound_facts(conn, AGENT, after_id=0, limit=10)
        assert [f.content for f in parent_facts] == ["Report from air"]
        assert parent_facts[0].receipt.principal.value == f"agent:{_CHILD_ONE}"


async def test_cross_machine_operator_relay_rolls_up_remote_hidden_worker(
    tmp_path: Path,
) -> None:
    running, finish = asyncio.Event(), asyncio.Event()

    async def blocking_execute(turn: HostTurnInput) -> HostTurnResult:
        running.set()
        _ = await finish.wait()
        return HostTurnResult(
            harness=Harness.CLAUDE_CODE.value,
            session_id="fixture-session",
            provider_turn_id=turn.inbound.content,
            evidence_ref="sealed:" + turn.inbound.content,
            reply_ref="reply:" + turn.inbound.content,
        )

    async with _two_node_cluster(tmp_path, air_execute=blocking_execute) as (mini, air):
        alias = await mini.calls.spawn_remote(
            AGENT,
            _PARENT_ALIAS,
            "air",
            SpawnAgent(
                prompt="Remote hidden task",
                label="Air Worker",
                operation_key="w5-rollup-1",
                model="child-model",
                machine="air",
                display_to_user=False,
            ),
            require_claim,
        )

        async def unused(*_args: object) -> tuple[int, bytes, str]:
            raise AssertionError("Live roster must use the read-only activity path")

        relay = OperatorRelay(
            mini.writes,
            unused,
            lambda: (AGENT,),
            None,
            lambda: mini.now_box[0],
            mini.activity.read,
            mini.activity.children,
            remote_children=mini.workers_peer.query,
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
        async with asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(air.turns.run_next(_CHILD_ONE))
            try:
                _ = await asyncio.wait_for(running.wait(), timeout=3)
                active_row = await parent_row()
                assert active_row["active_workers_count"] == 1
                subagents = TypeAdapter(list[dict[str, object]]).validate_python(
                    active_row["subagents"]
                )
                assert len(subagents) == 1
                assert subagents[0]["agent"] == str(_CHILD_ONE)
                assert subagents[0]["alias"] == str(alias)
                assert subagents[0]["node"] == "air"
                assert subagents[0]["status"] == "running"
            finally:
                finish.set()
        assert (await parent_row()).get("active_workers_count", 0) == 0


async def test_host_sdk_enforces_local_and_target_permits_and_unknown_machine(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air), AsyncExitStack() as stack:
        aliases = LegacyAgentAliases({_PARENT_ALIAS: AGENT}, {AGENT: _PARENT_ALIAS})
        sdk_server = HostSDKServer(
            host_sdk_socket_path(mini.home, stack),
            Path(sys.executable),
            os.getppid(),
            mini.writes,
            mini.delivery,
            aliases=aliases,
        )
        sdk_server.register_managed_births(mini.birth)
        sdk_server.register_external_bridge(_sdk_bridge(mini, aliases))
        sdk = await stack.enter_async_context(serve_host_sdk(sdk_server, euid=os.geteuid()))
        _ = mini.writes.accept(
            InboundRequest(
                AGENT,
                OriginPrincipal(f"agent:{AGENT}"),
                OperationKey("turn-1"),
                "chat",
                "go",
            )
        )
        entered, release = asyncio.Event(), asyncio.Event()
        client = HostSDKClient(sdk.path)

        async def run_parent_turn(turn: HostTurnInput) -> HostTurnResult:
            with sdk.register_harness_process(AGENT, mini.home, os.getpid(), disabled=()):
                entered.set()
                _ = await release.wait()
            return HostTurnResult(
                harness="claude_code",
                session_id="s1",
                provider_turn_id="p1",
                evidence_ref="e1",
                reply_ref="r1",
            )

        parent_turns = HostTurnExecutor(mini.writes, run_parent_turn, lambda: mini.now_box[0])
        turn_task = asyncio.create_task(parent_turns.run_next(AGENT))
        _ = await asyncio.wait_for(entered.wait(), timeout=3)
        try:
            with pytest.raises(HostSDKError, match="invalid_request"):
                _ = await asyncio.to_thread(
                    client.spawn, SpawnAgent(model="child-model", machine="no-such-machine")
                )
            mini.now_box[0] = mini.now_box[0] + timedelta(days=5)
            air.now_box[0] = air.now_box[0] + timedelta(days=5)
            alias = await asyncio.to_thread(
                client.spawn,
                SpawnAgent(
                    model="child-model",
                    machine="AIR",
                    prompt="Hello via SDK",
                    operation_key="sdk-remote-1",
                ),
            )
            assert alias > 1000 and _CHILD_ONE in air.active
        finally:
            release.set()
            _ = await asyncio.wait_for(turn_task, timeout=3)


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
        return AgentHome(self.homes[0]) if agent == OTHER_AGENT else None

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        self.refreshed += 1
        _ = self.homes.pop(0)
        return set()


async def test_agent_call_names_its_home(
    tmp_path: Path,
) -> None:
    host = _node(tmp_path / "air", "air", "air")
    service = AgentPeerCalls(
        host,
        HostTurnExecutor(host, _unexpected, _now),
        _nonce_factory(),
        AgentMessageDelivery(host),
        projection=ProjectionReader(host, now=_now),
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
    turns = HostTurnExecutor(host, _unexpected, _now)
    locator = _MovingLocator()
    addressed: list[str] = []
    async with _wire(host, turns, lose_ack=False) as (forward, _server):

        async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
            addressed.append(packet.audience)
            if packet.audience == "laptop-air":
                raise PeerHTTPStatusError(421)
            return await forward(packet)

        calls = AgentPeerCalls(
            ingress,
            HostTurnExecutor(ingress, _unexpected, _now),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=locator),
            exchange,
            projection=ProjectionReader(ingress, now=_now),
            read_attached_status=_no_attached_status,
        )
        status = ReadAgentStatus(target=42)
        assert await calls.call(AGENT, OTHER_AGENT, status, require_claim) == AgentStatusRead(
            status="idling"
        )
    assert (addressed, locator.refreshed) == (["laptop-air", "air"], 1)
