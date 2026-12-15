import sqlite3
from asyncio import Server
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    OperationKey,
    OperationKeyConflictError,
)
from base.agents.inbox.sqlite_store import OwnerInboundFact, read_inbound_facts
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
)
from base.cluster.authority.peer_contract.trust import OPERATOR, PeerContractError, body_digest
from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    INBOX_ACK,
    INBOX_REDIRECT,
    AckBody,
    AgentMessagePacket,
    AgentMessageScope,
    signed_message_packet,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

_KEY = OperationKey("operation-1")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


def _database(delivery: AgentMessageDelivery, agent: UUID) -> Path:
    return delivery.writes.node.agent_state_dir / str(agent) / "agent.db"


def _delivery(path: Path, node: str) -> AgentMessageDelivery:
    path.mkdir()
    genesis = signed_membership()
    log = MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), body_digest(genesis.signing_bytes()))
    writes = OwnerLocalWrites(
        OwnerLocalNode(path, path / "node.db", log, node, False, 2, Lock()),
        lambda _principal, _target: True,
        _NoWake(),
    )
    writes.append_membership(genesis)
    return AgentMessageDelivery(writes, KEYS[node].sign)


def _activate(delivery: AgentMessageDelivery, chain: tuple[PlacementLink, ...]) -> None:
    _database(delivery, chain[-1].agent).parent.mkdir(exist_ok=True)
    delivery.writes.activate(chain[-1].agent, chain)


def _observe(delivery: AgentMessageDelivery, chain: tuple[PlacementLink, ...]) -> None:
    _database(delivery, chain[-1].agent).parent.mkdir(exist_ok=True)
    delivery.writes.observe(chain[-1].agent, chain)


def _pair(path: Path) -> tuple[AgentMessageDelivery, AgentMessageDelivery]:
    source, target = _delivery(path / "mini", "mini"), _delivery(path / "air", "air")
    origin = signed_link(
        index=0,
        owner="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    _activate(source, (origin,))
    _activate(target, (signed_origin("air"),))
    _observe(source, (signed_origin("air"),))
    return source, target


def _restart(delivery: AgentMessageDelivery) -> AgentMessageDelivery:
    return replace(
        delivery,
        writes=replace(delivery.writes, node=replace(delivery.writes.node, commit_gate=Lock())),
    )


def _facts(delivery: AgentMessageDelivery, agent: UUID = AGENT) -> list[OwnerInboundFact]:
    with read_transaction(_database(delivery, agent), timeout_s=2) as conn:
        return read_inbound_facts(conn, agent, after_id=0, limit=10)


def _transfer_snapshot(
    previous: AgentMessageDelivery, successor: AgentMessageDelivery, origin: PlacementLink
) -> tuple[PlacementLink, ...]:
    agent = origin.agent
    previous.writes.freeze_for_transfer(agent)
    dest = _database(successor, agent)
    dest.parent.mkdir(exist_ok=True)
    with (
        closing(sqlite3.connect(_database(previous, agent))) as source,
        closing(sqlite3.connect(dest)) as target,
    ):
        source.backup(target)
    next_owner = signed_link(
        index=origin.generation + 1,
        owner=successor.writes.node.local_node,
        kind=LinkKind.HANDOFF,
        previous=origin,
        signer=origin.owner_node,
        agent=agent,
    )
    chain = (origin, next_owner)
    _observe(previous, chain)
    _activate(successor, chain)
    return chain


def _port(server: Server) -> int:
    address = object_of(server.sockets[0].getsockname)
    match address:
        case (str(), int() as port):
            return port
        case _:
            raise ValueError("not a loopback IPv4 address")


@asynccontextmanager
async def _serve(delivery: AgentMessageDelivery, *, port: int = 0) -> AsyncGenerator[Server]:
    route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b"{}"),
        extra_routes={route: agent_message_peer_route(delivery)},
        body_limits={route: MAX_AGENT_MESSAGE_PACKET_BYTES},
    )
    async with server:
        yield server


async def test_empty_outbox_scan_does_not_install_outbox_schema(tmp_path: Path) -> None:
    source, _ = _pair(tmp_path)

    async def unexpected(_packet: AgentMessagePacket) -> AgentMessagePacket:
        pytest.fail("an empty outbox cannot send")

    assert await source.dispatch_pending(OTHER_AGENT, unexpected) == 0
    with read_transaction(_database(source, OTHER_AGENT), timeout_s=2) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'agent_message_outbox'"
            ).fetchone()
            is None
        )


async def test_http_restart_partition_and_lost_ack_replay_from_durable_outbox(
    tmp_path: Path,
) -> None:
    source, target = _pair(tmp_path)
    async with _serve(target) as listener:
        port = _port(listener)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello").receipt is None
    with pytest.raises(OperationKeyConflictError):
        _ = source.enqueue(OTHER_AGENT, AGENT, _KEY, "different text")

    source = _restart(source)
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        exchange = AgentMessagePeerExchange(
            client, lambda _node: httpx.URL(f"http://127.0.0.1:{port}")
        )
        assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
        assert _facts(target) == []

        async def lose_committed_reply(packet: AgentMessagePacket) -> AgentMessagePacket:
            _ = await exchange(packet)
            raise ConnectionError("response lost before sender settlement")

        async with _serve(_restart(target), port=port):
            assert await source.dispatch_pending(OTHER_AGENT, lose_committed_reply) == 0
            (committed,) = _facts(target)
            assert committed.content == "hello"
            source = _restart(source)
            assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello").receipt is None
            assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
            assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello").receipt == committed.receipt
            assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
            assert _facts(target) == [committed]


async def test_failed_recipient_transaction_keeps_outbox_pending(tmp_path: Path) -> None:
    source, target = _pair(tmp_path)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "rollback").receipt is None
    with write_transaction(_database(target, AGENT), darwin=False, timeout_s=2) as conn:
        _ = conn.execute("""
            CREATE TRIGGER fail_receipt BEFORE INSERT ON owner_inbox_receipts BEGIN
                SELECT RAISE(ABORT, 'injected receipt failure');
            END
        """)
    async with _serve(target) as listener, httpx.AsyncClient(timeout=2, trust_env=False) as client:
        port = _port(listener)
        exchange = AgentMessagePeerExchange(
            client, lambda _node: httpx.URL(f"http://127.0.0.1:{port}")
        )
        assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
        assert _facts(target) == []
        assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "rollback").receipt is None
        with write_transaction(_database(target, AGENT), darwin=False, timeout_s=2) as conn:
            _ = conn.execute("DROP TRIGGER fail_receipt")
        assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1


async def test_rejects_wrong_signature_and_signed_ack_for_another_attempt(tmp_path: Path) -> None:
    source, target = _pair(tmp_path)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "secure").receipt is None

    async def substitute_signer(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        envelope = reply.envelope
        return replace(
            reply, envelope=replace(envelope, signature=KEYS["laptop-air"].sign(envelope.signing_bytes()))
        )

    async def substitute_attempt(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        incorrect = AckBody.decode(reply.body).model_copy(update={"attempt": "0" * 64})
        return signed_message_packet(
            KEYS["air"].sign,
            AgentMessageScope(CLUSTER, "air", "mini", AGENT, 0),
            action=INBOX_ACK,
            body=incorrect.body(),
        )

    for exchange in (substitute_signer, substitute_attempt):
        assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
        assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "secure").receipt is None

    async def valid(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, valid) == 1
    assert len(_facts(target)) == 1


async def test_signed_redirect_preserves_original_receipt_across_target_handoff(
    tmp_path: Path,
) -> None:
    source, target = _pair(tmp_path)
    successor = _delivery(tmp_path / "laptop-air", "laptop-air")
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "moving target").receipt is None

    async def commit_and_lose_reply(packet: AgentMessagePacket) -> AgentMessagePacket:
        _ = target.receive(packet)
        raise ConnectionError("response lost")

    assert await source.dispatch_pending(OTHER_AGENT, commit_and_lose_reply) == 0
    (committed,) = _facts(target)
    _ = _transfer_snapshot(target, successor, signed_origin("air"))
    addressed: list[str] = []

    async def substitute_placement(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        assert reply.envelope.action == INBOX_REDIRECT
        genesis = reply.placement[0]
        different_grant = signed_link(
            index=1, owner="mini", kind=LinkKind.HANDOFF, previous=genesis, signer="air"
        )
        return replace(reply, placement=(genesis, different_grant))

    assert await source.dispatch_pending(OTHER_AGENT, substitute_placement) == 0
    with write_transaction(source.writes.node.node_database, timeout_s=0, darwin=False):
        assert source.writes.read_route_snapshot(AGENT)[1].owner_node == "air"

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        node = packet.envelope.audience_node
        addressed.append(node)
        reply = {"air": target, "laptop-air": successor}[node].receive(packet)
        if node == "air":
            assert reply.envelope.action == INBOX_REDIRECT
        return reply

    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
    assert addressed == ["air", "laptop-air"]
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "moving target").receipt == committed.receipt
    assert _facts(successor) == [committed]


async def test_source_handoff_moves_pending_and_fences_old_origin(tmp_path: Path) -> None:
    source, target = _pair(tmp_path)
    successor = _delivery(tmp_path / "laptop-air", "laptop-air")
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "moving source").receipt is None
    old_packets: list[AgentMessagePacket] = []

    async def hold(packet: AgentMessagePacket) -> AgentMessagePacket:
        old_packets.append(packet)
        raise ConnectionError("target offline")

    assert await source.dispatch_pending(OTHER_AGENT, hold) == 0
    _, _, origin = source.writes.read_route_snapshot(OTHER_AGENT)
    _ = _transfer_snapshot(source, successor, origin[0])
    _observe(successor, (signed_origin("air"),))
    assert await source.dispatch_pending(OTHER_AGENT, hold) == 0

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        assert packet.envelope.sender_node == "laptop-air" and packet.envelope.generation == 1
        return target.receive(packet)

    assert await successor.dispatch_pending(OTHER_AGENT, exchange) == 1
    with pytest.raises(PeerContractError, match="does not hold the current generation"):
        _ = target.receive(old_packets[0])
    (committed,) = _facts(target)
    assert committed.receipt.principal.value == f"agent:{OTHER_AGENT}"
    assert successor.enqueue(OTHER_AGENT, AGENT, _KEY, "moving source").receipt == committed.receipt


async def test_same_node_and_fair_retry_when_first_target_has_no_route(tmp_path: Path) -> None:
    source, target = _pair(tmp_path)
    unreachable = UUID("0190a000-0000-7000-8000-000000000003")
    assert source.enqueue(OTHER_AGENT, unreachable, _KEY, "later").receipt is None
    other_key = OperationKey("local")
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, other_key, "local").receipt is None

    async def unexpected(packet: AgentMessagePacket) -> AgentMessagePacket:
        raise AssertionError("no peer exchange expected")

    assert await source.dispatch_pending(OTHER_AGENT, unexpected, limit=1) == 0
    assert await source.dispatch_pending(OTHER_AGENT, unexpected, limit=1) == 1
    (local,) = _facts(source, OTHER_AGENT)
    assert local.content == "local"
    assert _facts(target) == []
    source.writes.freeze_for_transfer(OTHER_AGENT)
    assert await source.dispatch_pending(OTHER_AGENT, unexpected) == 0
    with pytest.raises(AgentFrozenError):
        _ = source.enqueue(OTHER_AGENT, OTHER_AGENT, OperationKey("too late"), "frozen")


async def test_ack_from_superseded_target_cannot_settle_pending_message(tmp_path: Path) -> None:
    source, target = _pair(tmp_path)
    successor = _delivery(tmp_path / "laptop-air", "laptop-air")
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "in flight").receipt is None

    async def delayed_ack(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        chain = _transfer_snapshot(target, successor, signed_origin("air"))
        _observe(source, chain)
        return reply

    assert await source.dispatch_pending(OTHER_AGENT, delayed_ack) == 0
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "in flight").receipt is None

    async def latest_owner(packet: AgentMessagePacket) -> AgentMessagePacket:
        assert packet.envelope.audience_node == "laptop-air"
        return successor.receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, latest_owner) == 1
    (received,) = _facts(successor)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "in flight").receipt == received.receipt
    assert received.receipt.generation == 0
