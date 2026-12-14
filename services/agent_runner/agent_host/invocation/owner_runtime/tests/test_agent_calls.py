import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Callable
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

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.owner_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    InterruptAgent,
    OwnerSDKClient,
    OwnerSDKError,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
    PeerMessageExchange,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import AgentMessagePacket
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.owner_sdk import (
    OwnerSDKServer,
    owner_sdk_socket_path,
    serve_owner_sdk,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.agent_call_wire import (
    AGENT_CALL,
    AgentCall,
    Interrupt,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_wire import (
    OperatorPeerGrant,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provider_settings import (
    resolve_target_machine,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)

from .birth_fixture import (
    CROSS_CHILD_ONE as _CHILD_ONE,
)
from .birth_fixture import (
    CROSS_PARENT_ALIAS as _PARENT_ALIAS,
)
from .birth_fixture import (
    two_node_birth_cluster as _two_node_cluster,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == OTHER_AGENT


def _node(path: Path, name: str, source: PlacementLink, target: PlacementLink) -> OwnerLocalWrites:
    path.mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    writes = OwnerLocalWrites(
        OwnerLocalNode(path, path / "node.db", log, name, False, 2, Lock()),
        lambda caller, agent: caller.value == f"agent:{AGENT}" and agent == OTHER_AGENT,
        _Wake(),
    )
    writes.append_membership(genesis)
    for placement in (source, target):
        (path / str(placement.agent)).mkdir()
        change = writes.activate if placement.owner_node == name else writes.observe
        change(placement.agent, (placement,))
    return writes


def _now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _nonce_factory() -> Callable[[], str]:
    sequence = count()
    return lambda: f"operation-{next(sequence)}"


def _submit(writes: OwnerLocalWrites, key: str) -> None:
    _ = writes.accept(
        InboundRequest(
            OTHER_AGENT,
            0,
            OriginPrincipal(f"agent:{AGENT}"),
            OperationKey(key),
            "chat",
            key,
        )
    )


async def _unexpected(_turn: OwnerTurnInput) -> OwnerTurnResult:
    raise AssertionError("the source must not execute a target turn")


@asynccontextmanager
async def _wire(
    owner: OwnerLocalWrites, turns: OwnerTurnExecutor, *, lose_ack: bool
) -> AsyncGenerator[tuple[PeerMessageExchange, asyncio.Server]]:
    signer = AgentMessageDelivery(owner, KEYS[owner.node.local_node].sign)
    service = AgentPeerCalls(owner, turns, _nonce_factory(), signer)
    route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={
            route: agent_message_peer_route(signer, agent_call=(AGENT_CALL, service.receive))
        },
    )
    address = object_of(server.sockets[0].getsockname)
    match address:
        case (str() as host, int() as port):
            url = httpx.URL(f"http://{host}:{port}")
        case _:
            raise AssertionError("fixture server did not bind IPv4")

    async with server, httpx.AsyncClient(timeout=3, trust_env=False) as http:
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


def require_claim(_conn: Connection, generation: int) -> None:
    assert generation == 0


async def _check_replay(
    owner: OwnerLocalWrites,
    turns: OwnerTurnExecutor,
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
    with owner.local_turn_transaction(OTHER_AGENT, write=False) as (conn, _state):
        facts = read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=20)
    assert [fact.content for fact in facts] == ["first", "next", "stop this work", "now idle"]


@pytest.mark.parametrize("remote", [False, True])
async def test_agent_peer_reads_and_interrupt_replay_leave_the_next_turn_running(
    tmp_path: Path, remote: bool
) -> None:
    source = signed_origin("mini")
    target = signed_link(
        index=0,
        owner="air" if remote else "mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer="operator",
        agent=OTHER_AGENT,
    )
    ingress = _node(tmp_path / "source", "mini", source, target)
    owner = _node(tmp_path / "target", "air", source, target) if remote else ingress
    entered: asyncio.Queue[str] = asyncio.Queue()
    finish = asyncio.Event()

    async def execute(turn: OwnerTurnInput) -> OwnerTurnResult:
        text = turn.inbound.content
        entered.put_nowait(text)
        try:
            _ = await finish.wait()
        except asyncio.CancelledError:
            assert text == "first"
        return OwnerTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id=text,
            evidence_ref="sealed:" + text,
            reply_ref="reply:" + text,
        )

    async def resolve(_agent: UUID, result: OwnerTurnResult) -> str:
        return "verified " + result.provider_turn_id

    turns = OwnerTurnExecutor(owner, execute, _now, resolve_reply=resolve)
    async with _wire(owner, turns, lose_ack=remote) as (exchange, server):
        calls = AgentPeerCalls(
            ingress,
            turns if not remote else OwnerTurnExecutor(ingress, _unexpected, _now),
            _nonce_factory(),
            AgentMessageDelivery(ingress, KEYS["mini"].sign),
            exchange,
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
        _submit(owner, "first")
        _submit(owner, "next")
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
        await _check_replay(owner, turns, calls, entered, finish, request)
        if remote:
            server.close()
            await server.wait_closed()
            with pytest.raises(ConnectionError):
                _ = await calls.call(AGENT, OTHER_AGENT, status, require_claim)
            with pytest.raises(ConnectionError):
                _ = await calls.call(AGENT, OTHER_AGENT, last, require_claim)


def test_resolve_target_machine_aliases_and_refusals() -> None:
    peers = frozenset({"company-air", "company-mini", "macbook-air"})
    assert resolve_target_machine(None, local_node="macmini", peer_nodes=peers) == "macmini"
    assert resolve_target_machine("mac-mini", local_node="macmini", peer_nodes=peers) == "macmini"
    assert (
        resolve_target_machine("company_air", local_node="macmini", peer_nodes=peers)
        == "company-air"
    )
    assert (
        resolve_target_machine("Company Mini", local_node="macmini", peer_nodes=peers)
        == "company-mini"
    )
    assert (
        resolve_target_machine("macbookair", local_node="macmini", peer_nodes=peers)
        == "macbook-air"
    )
    with pytest.raises(ValueError, match="blank"):
        _ = resolve_target_machine("   ", local_node="macmini", peer_nodes=peers)
    with pytest.raises(ValueError, match="Unknown target machine"):
        _ = resolve_target_machine("unknown-machine", local_node="macmini", peer_nodes=peers)


async def test_cross_machine_fork_refused_cleanly(tmp_path: Path) -> None:
    child_script = Path(__file__).with_name("sdk_tool_child.py")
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

    async def blocking_execute(turn: OwnerTurnInput) -> OwnerTurnResult:
        running.set()
        _ = await finish.wait()
        return OwnerTurnResult(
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

        grant = OperatorPeerGrant(
            domain="meiva.operator-peer-grant.v1",
            cluster=CLUSTER,
            ingress="mini",
            audience="mini",
            agent=AGENT,
            generation=0,
            actions=("timeline",),
        )
        relay = OperatorRelay(
            mini.writes,
            unused,
            (grant,),
            None,
            None,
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


async def test_owner_sdk_enforces_local_and_target_permits_and_unknown_machine(
    tmp_path: Path,
) -> None:
    async with _two_node_cluster(tmp_path) as (mini, air), AsyncExitStack() as stack:
        sdk = await stack.enter_async_context(
            serve_owner_sdk(
                OwnerSDKServer(
                    owner_sdk_socket_path(mini.home, stack),
                    Path(sys.executable),
                    os.getppid(),
                    mini.writes,
                    mini.delivery,
                    aliases=LegacyAgentAliases(
                        "a" * 64, {_PARENT_ALIAS: AGENT}, {AGENT: _PARENT_ALIAS}
                    ),
                ),
                euid=os.geteuid(),
            )
        )
        sdk.register_managed_births(mini.birth)
        sdk.register_peer_calls(mini.calls)
        _ = mini.writes.accept(
            InboundRequest(
                AGENT,
                0,
                OriginPrincipal(f"agent:{AGENT}"),
                OperationKey("turn-1"),
                "chat",
                "go",
            )
        )
        entered, release = asyncio.Event(), asyncio.Event()
        client = OwnerSDKClient(sdk.path)

        async def run_parent_turn(turn: OwnerTurnInput) -> OwnerTurnResult:
            with sdk.register_native_child(turn, mini.home, os.getpid()):
                entered.set()
                _ = await release.wait()
            return OwnerTurnResult(
                harness="claude_code",
                session_id="s1",
                provider_turn_id="p1",
                evidence_ref="e1",
                reply_ref="r1",
            )

        parent_turns = OwnerTurnExecutor(mini.writes, run_parent_turn, lambda: mini.now_box[0])
        turn_task = asyncio.create_task(parent_turns.run_next(AGENT))
        _ = await asyncio.wait_for(entered.wait(), timeout=3)
        try:
            with pytest.raises(OwnerSDKError, match="invalid_request"):
                _ = await asyncio.to_thread(
                    client.spawn, SpawnAgent(model="child-model", machine="no-such-machine")
                )
            mini.now_box[0] = mini.now_box[0] + timedelta(days=5)
            with pytest.raises(OwnerSDKError, match="unauthorized"):
                _ = await asyncio.to_thread(
                    client.spawn, SpawnAgent(model="child-model", machine="air")
                )
            mini.now_box[0] = datetime(2026, 12, 13, tzinfo=UTC)
            air.now_box[0] = air.now_box[0] + timedelta(days=5)
            with pytest.raises(OwnerSDKError, match="unauthorized"):
                _ = await asyncio.to_thread(
                    client.spawn, SpawnAgent(model="child-model", machine="air")
                )
            air.now_box[0] = datetime(2026, 12, 13, tzinfo=UTC)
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
