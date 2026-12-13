import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

import httpx
import pytest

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
    ReadAgentLastMessage,
    ReadAgentStatus,
)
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
from services.agent_runner.agent_host.invocation.owner_runtime.peer.agent_call_wire import (
    AGENT_CALL,
    AgentCall,
    Interrupt,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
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
