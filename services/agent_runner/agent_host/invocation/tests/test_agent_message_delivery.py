import json
import sqlite3
from asyncio import Server
from base64 import b64decode, b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.inbox.host_write import (
    AgentFrozenError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    install_inbox_schema,
    read_inbound_facts,
)
from base.cluster.authority.generation import UnsupportedGenerationError
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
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
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    ExternalInboxRoute,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    INBOX_ACCEPT,
    INBOX_ACK,
    AckBody,
    AgentMessagePacket,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites

_KEY = OperationKey("operation-1")
_PACKET = TypeAdapter(dict[str, str])


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


@dataclass
class _Directory:
    """A stand-in for the peer directory: the host each peer reports for its own Agents."""

    homes: dict[UUID, AgentHome]
    forgotten: list[UUID] = field(default_factory=list[UUID])
    silent: set[str] = field(default_factory=set[str])

    async def locate(self, agent: UUID) -> AgentHome | None:
        return self.homes.get(agent)

    def forget(self, agent: UUID) -> None:
        self.forgotten.append(agent)

    async def refresh(self) -> set[str]:
        return set(self.silent)


def _database(delivery: AgentMessageDelivery, agent: UUID) -> Path:
    return delivery.writes.node.agent_state_dir / str(agent) / "agent.db"


def _delivery(
    path: Path,
    node: str,
    directory: _Directory | None = None,
    *,
    revoked: frozenset[str] = frozenset(),
) -> AgentMessageDelivery:
    path.mkdir()
    genesis = signed_membership(revoked=revoked)
    log = MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), body_digest(genesis.signing_bytes()))
    writes = HostLocalWrites(
        HostLocalNode(path, path / "node.db", log, node, False, 2, Lock()),
        lambda _principal, _target: True,
        _NoWake(),
    )
    writes.append_membership(genesis)
    return AgentMessageDelivery(writes, locator=directory)


def _activate(delivery: AgentMessageDelivery, chain: tuple[PlacementLink, ...]) -> None:
    _database(delivery, chain[-1].agent).parent.mkdir(exist_ok=True)
    delivery.writes.activate(chain[-1].agent, chain)
    record_local(
        delivery.writes.node.node_database, delivery.writes.node.local_node, chain[-1].agent
    )


def _pair(path: Path) -> tuple[AgentMessageDelivery, AgentMessageDelivery, _Directory]:
    directory = _Directory({AGENT: AgentHome("air", 0)})
    source = _delivery(path / "mini", "mini", directory)
    target = _delivery(path / "air", "air")
    origin = signed_link(
        index=0,
        host="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    _activate(source, (origin,))
    _activate(target, (signed_origin("air"),))
    return source, target, directory


def _restart(delivery: AgentMessageDelivery) -> AgentMessageDelivery:
    return replace(
        delivery,
        writes=replace(delivery.writes, node=replace(delivery.writes.node, commit_gate=Lock())),
    )


def _facts(delivery: AgentMessageDelivery, agent: UUID = AGENT) -> list[HostInboundFact]:
    with read_transaction(_database(delivery, agent), timeout_s=2) as conn:
        return read_inbound_facts(conn, agent, after_id=0, limit=10)


def _move(previous: AgentMessageDelivery, successor: AgentMessageDelivery) -> None:
    """Copy the target Agent's database to its next host and hand its placement over."""
    origin = signed_origin(previous.writes.node.local_node)
    previous.writes.freeze_for_transfer(AGENT)
    dest = _database(successor, AGENT)
    dest.parent.mkdir(exist_ok=True)
    with (
        closing(sqlite3.connect(_database(previous, AGENT))) as source,
        closing(sqlite3.connect(dest)) as target,
    ):
        source.backup(target)
    handoff = signed_link(
        index=1,
        host=successor.writes.node.local_node,
        kind=LinkKind.HANDOFF,
        previous=origin,
        signer=origin.host_node,
        agent=AGENT,
    )
    previous.writes.observe(AGENT, (origin, handoff))
    successor.writes.activate(AGENT, (origin, handoff))
    record_local(successor.writes.node.node_database, successor.writes.node.local_node, AGENT)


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
    source, _, _ = _pair(tmp_path)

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
    source, target, _ = _pair(tmp_path)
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
            assert committed.receipt.principal.value == f"agent:{OTHER_AGENT}"
            source = _restart(source)
            assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello").receipt is None
            assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
            assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello").receipt == committed.receipt
            assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
            assert _facts(target) == [committed]


async def test_route_refuses_a_non_member_sender_and_a_packet_for_another_node(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air", revoked=frozenset({"laptop-air"}))
    _activate(target, (signed_origin("air"),))
    body = (
        b'{"agent":"' + str(AGENT).encode() + b'","routed_generation":0,"operation_key":"k",'
        b'"kind":"message","content":"hi","payload_json":null}'
    )
    async with _serve(target) as listener, httpx.AsyncClient(timeout=2, trust_env=False) as client:
        port = _port(listener)
        exchange = AgentMessagePeerExchange(
            client, lambda _node: httpx.URL(f"http://127.0.0.1:{port}")
        )
        for sender, audience in (("laptop-air", "air"), ("evil", "air"), ("air", "air"), ("mini", "laptop-air")):
            packet = AgentMessagePacket(sender, audience, OTHER_AGENT, INBOX_ACCEPT, body)
            with pytest.raises(PeerHTTPStatusError) as refused:
                _ = await exchange(packet)
            assert refused.value.status == 403, (sender, audience)
        assert _facts(target) == []
        reply = await exchange(AgentMessagePacket("mini", "air", OTHER_AGENT, INBOX_ACCEPT, body))
        assert (reply.action, reply.sender, reply.audience) == (INBOX_ACK, "air", "mini")
        assert len(_facts(target)) == 1


async def test_failed_recipient_transaction_keeps_outbox_pending(tmp_path: Path) -> None:
    source, target, _ = _pair(tmp_path)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "rollback").receipt is None
    with write_transaction(_database(target, AGENT), darwin=False, timeout_s=2) as conn:
        _ = conn.execute("""
            CREATE TRIGGER fail_receipt BEFORE INSERT ON host_inbox_receipts BEGIN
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


async def test_rejects_an_ack_for_another_attempt_or_from_another_node(tmp_path: Path) -> None:
    source, target, _ = _pair(tmp_path)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "secure").receipt is None

    async def substitute_sender(packet: AgentMessagePacket) -> AgentMessagePacket:
        return replace(target.receive(packet), sender="laptop-air")

    async def substitute_attempt(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        incorrect = AckBody.decode(reply.body).model_copy(update={"attempt": "0" * 64})
        return AgentMessagePacket("air", "mini", AGENT, INBOX_ACK, incorrect.body())

    for exchange in (substitute_sender, substitute_attempt):
        assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
        assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "secure").receipt is None

    async def valid(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, valid) == 1
    assert len(_facts(target)) == 1


async def test_moved_target_is_located_again_and_keeps_its_original_receipt(
    tmp_path: Path,
) -> None:
    source, target, directory = _pair(tmp_path)
    successor = _delivery(tmp_path / "laptop-air", "laptop-air")
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "moving target").receipt is None

    async def commit_and_lose_reply(packet: AgentMessagePacket) -> AgentMessagePacket:
        _ = target.receive(packet)
        raise ConnectionError("response lost")

    assert await source.dispatch_pending(OTHER_AGENT, commit_and_lose_reply) == 0
    assert directory.forgotten == [AGENT]
    (committed,) = _facts(target)
    _move(target, successor)
    addressed: list[str] = []

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        addressed.append(packet.audience)
        return {"air": target, "laptop-air": successor}[packet.audience].receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 0
    directory.homes[AGENT] = AgentHome("laptop-air", 1)
    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
    assert addressed == ["air", "laptop-air"]
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "moving target").receipt == committed.receipt
    assert _facts(successor) == [committed]


async def test_same_node_and_fair_retry_when_first_target_has_no_host(tmp_path: Path) -> None:
    source, target, directory = _pair(tmp_path)
    directory.silent.add("ubuntu")  # a peer that may host it does not answer: keep retrying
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


_GONE = UUID("0190a000-0000-7000-8000-000000000003")


async def _unexpected(packet: AgentMessagePacket) -> AgentMessagePacket:
    raise AssertionError("no peer exchange expected")


async def test_a_target_no_host_reports_is_dead_lettered_once_every_peer_answered(
    tmp_path: Path,
) -> None:
    source, _, directory = _pair(tmp_path)
    _ = source.enqueue(OTHER_AGENT, _GONE, _KEY, "to a deleted agent")
    directory.silent.add("ubuntu")

    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 0
    assert source.pending(OTHER_AGENT) == ((_GONE, 1, None),)

    directory.silent.clear()
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 1
    ((target, count, reason),) = source.pending(OTHER_AGENT)
    assert (target, count) == (_GONE, 1)
    assert reason is not None and "no host in the cluster hosts this agent" in reason
    # Terminal: the outbox no longer retries it.
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 0


async def test_a_message_for_an_external_agent_settles_in_its_inbox(tmp_path: Path) -> None:
    source, _, _ = _pair(tmp_path)
    route = ExternalInboxRoute()
    source = replace(source, external=route)
    _ = source.enqueue(OTHER_AGENT, _GONE, _KEY, "hello external")

    # Until the bridge binds the route, the message waits instead of dead-lettering.
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 0
    assert source.pending(OTHER_AGENT) == ((_GONE, 1, None),)

    delivered: list[tuple[UUID, str, str]] = []

    def deliver(
        target: UUID, principal: OriginPrincipal, content: str, key: OperationKey
    ) -> int | None:
        if target != _GONE:
            return None
        delivered.append((target, principal.value, content))
        return 7

    route.deliver = deliver
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 1
    assert delivered == [(_GONE, f"agent:{OTHER_AGENT}", "hello external")]
    assert source.pending(OTHER_AGENT) == ()
    receipt = source.enqueue(OTHER_AGENT, _GONE, _KEY, "hello external").receipt
    assert receipt is not None and receipt.inbox_id == 7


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


def _inbound(key: str, generation: int | None) -> bytes:
    fields: dict[str, object] = {
        "agent": str(AGENT),
        "operation_key": key,
        "kind": "message",
        "content": key,
        "payload_json": None,
    }
    if generation is not None:
        fields["routed_generation"] = generation
    return json.dumps(fields).encode()


async def test_route_reads_an_absent_or_zero_generation_and_refuses_another(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air")
    _activate(target, (signed_origin("air"),))
    handler = agent_message_peer_route(target)
    replies = [
        await handler(
            _raw(AgentMessagePacket("mini", "air", OTHER_AGENT, INBOX_ACCEPT, _inbound(key, g)))
        )
        for key, g in (("absent", None), ("zero", 0), ("one", 1))
    ]
    assert [(status, body) for status, body, _ in replies][2] == (
        422,
        b'{"code":"unsupported_generation"}',
    )
    for status, raw, _ in replies[:2]:
        assert status == 200
        ack = AckBody.decode(b64decode(_PACKET.validate_json(raw)["body"]))
        assert ack.receipt_generation == 0, "a sender still names generation 0"
    assert [fact.content for fact in _facts(target)] == ["absent", "zero"]


def test_ack_reads_an_absent_or_zero_generation_and_refuses_another() -> None:
    fields = {"attempt": "a" * 64, "digest": "b" * 64, "inbox_id": 1}
    assert AckBody.decode(json.dumps(fields, separators=(",", ":")).encode()).inbox_id == 1
    zero = AckBody(attempt="a" * 64, digest="b" * 64, receipt_generation=0, inbox_id=1)
    assert AckBody.decode(zero.body()) == zero
    with pytest.raises(UnsupportedGenerationError):
        _ = AckBody.decode(zero.model_copy(update={"receipt_generation": 1}).body())


def test_an_agent_without_a_placement_chain_is_hosted_by_its_registry_row(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air")
    database = _database(target, AGENT)
    database.parent.mkdir()
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        AgentAuthorityStore(CLUSTER, AGENT, local_node="air").create_schema(conn)
        install_inbox_schema(conn)
    node_db = target.writes.node.node_database
    record_host(node_db, AGENT, "mini", local_node="air")
    assert target.local_home(AGENT) is None
    with (
        pytest.raises(NotHomeError) as refused,
        target.writes.local_turn_transaction(AGENT, write=False),
    ):
        pass
    assert refused.value.host_node == "mini"

    record_local(node_db, "air", AGENT)
    assert target.local_home(AGENT) == AgentHome("air", 0)
    reply = target.receive(
        AgentMessagePacket("mini", "air", OTHER_AGENT, INBOX_ACCEPT, _inbound("chainless", None))
    )
    assert reply.action == INBOX_ACK
    assert [fact.content for fact in _facts(target)] == ["chainless"]


def _outbox_times(delivery: AgentMessageDelivery, key: OperationKey) -> tuple[object, ...]:
    with read_transaction(_database(delivery, OTHER_AGENT), timeout_s=2) as conn:
        row = conn.execute(
            "SELECT enqueued_at, delivered_at FROM agent_message_outbox WHERE operation_key = ?",
            (key.value,),
        ).fetchone()
    assert row is not None
    return tuple(row)


async def test_enqueue_and_delivery_record_when_a_message_entered_and_left_its_outbox(
    tmp_path: Path,
) -> None:
    source, _, _ = _pair(tmp_path)
    key = OperationKey("timed")
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, key, "local").receipt is None
    enqueued, delivered = _outbox_times(source, key)
    assert isinstance(enqueued, str) and delivered is None
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, key, "local").receipt is None
    assert _outbox_times(source, key) == (enqueued, None), "a re-enqueue keeps the first time"

    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 1
    after, delivered = _outbox_times(source, key)
    assert after == enqueued and isinstance(delivered, str) and delivered >= enqueued
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, key, "local").receipt is not None
    assert _outbox_times(source, key) == (enqueued, delivered)


async def test_an_outbox_from_before_the_times_gains_them_and_its_old_rows_read_unknown(
    tmp_path: Path,
) -> None:
    source, _, _ = _pair(tmp_path)
    old = OperationKey("before-times")
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, old, "old").receipt is None
    database = _database(source, OTHER_AGENT)
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        _ = conn.execute("ALTER TABLE agent_message_outbox DROP COLUMN enqueued_at")
        _ = conn.execute("ALTER TABLE agent_message_outbox DROP COLUMN delivered_at")
    new = OperationKey("after-times")
    assert source.enqueue(OTHER_AGENT, OTHER_AGENT, new, "new").receipt is None
    assert _outbox_times(source, old) == (None, None)
    assert isinstance(_outbox_times(source, new)[0], str)
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 2
    assert _outbox_times(source, old)[0] is None
    assert isinstance(_outbox_times(source, old)[1], str), "delivery is a fact of its own"
