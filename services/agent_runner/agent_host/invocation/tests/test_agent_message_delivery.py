import json
import sqlite3
from asyncio import Server
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    request_digest,
)
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    install_inbox_schema,
    read_inbound_facts,
)
from base.api_contracts.inbox_delivery import InboxDelivery
from base.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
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
    PeerInbound,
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
    writes = HostLocalWrites(
        HostLocalNode(
            path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), node, False, 2, Lock()
        ),
        lambda _principal, _target: True,
        _NoWake(),
    )
    return AgentMessageDelivery(writes, locator=directory)


def _activate(delivery: AgentMessageDelivery, agent: UUID) -> None:
    _database(delivery, agent).parent.mkdir(exist_ok=True)
    delivery.writes.activate(agent)
    record_local(delivery.writes.node.host_db, delivery.writes.node.local_node, agent)


def _pair(path: Path) -> tuple[AgentMessageDelivery, AgentMessageDelivery, _Directory]:
    directory = _Directory({AGENT: AgentHome("air")})
    source = _delivery(path / "mini", "mini", directory)
    target = _delivery(path / "air", "air")
    _activate(source, OTHER_AGENT)
    _activate(target, AGENT)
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
    """Copy the target Agent's database to its next host and record the new host."""
    dest = _database(successor, AGENT)
    dest.parent.mkdir(exist_ok=True)
    with (
        closing(sqlite3.connect(_database(previous, AGENT))) as source,
        closing(sqlite3.connect(dest)) as target,
    ):
        source.backup(target)
    record_host(
        previous.writes.node.host_db,
        AGENT,
        successor.writes.node.local_node,
        local_node=previous.writes.node.local_node,
    )
    successor.writes.activate(AGENT)
    record_local(successor.writes.node.host_db, successor.writes.node.local_node, AGENT)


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
    hints: list[UUID] = []

    def hint(agent: UUID) -> None:
        assert _facts(target)[0].content == "hello"
        hints.append(agent)

    target = replace(target, writes=replace(target.writes, hint_client=hint))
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
            assert hints == [AGENT]


@pytest.mark.parametrize(
    ("delivery", "stored"),
    [
        (None, InboxDelivery.STEER),
        (InboxDelivery.STEER, InboxDelivery.STEER),
        (InboxDelivery.QUEUE, InboxDelivery.QUEUE),
    ],
)
async def test_local_and_remote_targets_store_the_chosen_delivery(
    tmp_path: Path, delivery: InboxDelivery | None, stored: InboxDelivery
) -> None:
    source, target, _ = _pair(tmp_path)
    local_key = OperationKey("local-delivery")
    remote_key = OperationKey("remote-delivery")
    assert (
        source.enqueue(OTHER_AGENT, OTHER_AGENT, local_key, "local", delivery=delivery).receipt
        is None
    )
    assert (
        source.enqueue(OTHER_AGENT, AGENT, remote_key, "remote", delivery=delivery).receipt is None
    )
    source = _restart(source)
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected, limit=1) == 1
    (local,) = _facts(source, OTHER_AGENT)
    assert (local.content, local.delivery) == ("local", stored)

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
    (remote,) = _facts(target)
    assert (remote.content, remote.delivery) == ("remote", stored)


def test_peer_inbound_rejects_an_unknown_delivery() -> None:
    body = json.dumps(
        {
            "agent": str(AGENT),
            "operation_key": "unknown-delivery",
            "kind": "message",
            "content": "hi",
            "payload_json": None,
            "delivery": "later",
        }
    ).encode()
    with pytest.raises(ValidationError):
        _ = PeerInbound.model_validate_json(body)


async def test_reusing_an_outbox_key_with_another_delivery_conflicts(tmp_path: Path) -> None:
    source, _, _ = _pair(tmp_path)
    assert (
        source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=InboxDelivery.QUEUE).receipt
        is None
    )
    assert (
        source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=InboxDelivery.QUEUE).receipt
        is None
    )
    with pytest.raises(OperationKeyConflictError):
        _ = source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=InboxDelivery.STEER)
    omitted = OperationKey("omitted-delivery")
    assert source.enqueue(OTHER_AGENT, AGENT, omitted, "hello").receipt is None
    with pytest.raises(OperationKeyConflictError):
        _ = source.enqueue(OTHER_AGENT, AGENT, omitted, "hello", delivery=InboxDelivery.QUEUE)


@pytest.mark.parametrize(
    ("stored", "retry"),
    [(None, InboxDelivery.STEER), (InboxDelivery.STEER, None)],
)
async def test_omitted_and_explicit_steer_retry_the_same_outbox_entry(
    tmp_path: Path, stored: InboxDelivery | None, retry: InboxDelivery | None
) -> None:
    source, target, _ = _pair(tmp_path)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=stored).receipt is None
    source = _restart(source)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=retry).receipt is None
    with read_transaction(_database(source, OTHER_AGENT), timeout_s=2) as conn:
        raw = object_of(
            conn.execute(
                "SELECT delivery FROM agent_message_outbox WHERE operation_key = ?",
                (_KEY.value,),
            ).fetchone
        )
    assert raw == (None if stored is None else stored.value,)

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    assert await source.dispatch_pending(OTHER_AGENT, exchange) == 1
    (fact,) = _facts(target)
    assert (fact.content, fact.delivery) == ("hello", InboxDelivery.STEER)
    assert source.enqueue(OTHER_AGENT, AGENT, _KEY, "hello", delivery=retry).receipt == fact.receipt


def test_ordinary_commit_hints_once_and_managed_wake_still_handles_replay(tmp_path: Path) -> None:
    _, target, _ = _pair(tmp_path)
    hints: list[UUID] = []
    wakes: list[UUID] = []

    class Wake:
        def wake(self, agent: UUID) -> None:
            wakes.append(agent)

    writes = replace(target.writes, waker=Wake(), hint_client=hints.append)
    request = InboundRequest(AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), _KEY, "chat", "hello")
    assert writes.accept(request).inserted
    assert not writes.accept(request).inserted
    assert hints == [AGENT]
    assert wakes == [AGENT, AGENT]


async def test_route_refuses_a_non_member_sender_and_a_packet_for_another_node(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air", revoked=frozenset({"laptop-air"}))
    _activate(target, AGENT)
    body = (
        b'{"agent":"' + str(AGENT).encode() + b'","operation_key":"k",'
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
    source = replace(
        source,
        writes=replace(
            source.writes,
            node=replace(source.writes.node, known_hosts=frozenset({"mini", "air", "laptop-air"})),
        ),
    )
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
    directory.homes[AGENT] = AgentHome("laptop-air")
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
    record_host(
        source.writes.node.host_db,
        OTHER_AGENT,
        "air",
        local_node=source.writes.node.local_node,
    )
    assert await source.dispatch_pending(OTHER_AGENT, unexpected) == 0
    with pytest.raises(NotCurrentHostError):
        _ = source.enqueue(OTHER_AGENT, OTHER_AGENT, OperationKey("too late"), "moved")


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


async def test_dead_lettering_a_reused_operation_key_refreshes_every_field(tmp_path: Path) -> None:
    source, _, _ = _pair(tmp_path)
    key = OperationKey("dead-reused")
    assert (
        source.enqueue(
            OTHER_AGENT, _GONE, key, "first", kind="message", delivery=InboxDelivery.QUEUE
        ).receipt
        is None
    )
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 1
    assert (
        source.enqueue(
            OTHER_AGENT, _GONE, key, "second", kind="chat", delivery=InboxDelivery.STEER
        ).receipt
        is None
    )
    assert await source.dispatch_pending(OTHER_AGENT, _unexpected) == 1
    expected_digest = request_digest(
        InboundRequest(
            _GONE,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            key,
            "chat",
            "second",
            delivery=InboxDelivery.STEER,
        )
    )
    with read_transaction(_database(source, OTHER_AGENT), timeout_s=2) as conn:
        row = object_of(
            conn.execute(
                "SELECT target, kind, content, payload_json, delivery, digest, reason "
                "FROM agent_message_dead_letter WHERE operation_key = ?",
                (key.value,),
            ).fetchone
        )
    match row:
        case (
            str() as target,
            str() as kind,
            str() as content,
            None,
            str() as delivery,
            str() as digest,
            str() as reason,
        ):
            assert (target, kind, content, delivery, digest) == (
                str(_GONE),
                "chat",
                "second",
                "steer",
                expected_digest,
            )
            assert "no host in the cluster hosts this agent" in reason
        case _:
            raise AssertionError(row)


def _inbound(key: str) -> bytes:
    fields = {"agent": str(AGENT), "operation_key": key, "kind": "message", "content": key}
    return json.dumps({**fields, "payload_json": None}).encode()


def test_an_agent_without_authority_tables_is_hosted_by_its_registry_row(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air")
    database = _database(target, AGENT)
    database.parent.mkdir()
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        AgentAuthorityStore(CLUSTER, AGENT, local_node="air").create_schema(conn)
        install_inbox_schema(conn)
    host_db = target.writes.node.host_db
    record_host(host_db, AGENT, "mini", local_node="air")
    assert target.local_home(AGENT) is None
    with (
        pytest.raises(NotHomeError) as refused,
        target.writes.local_turn_transaction(AGENT, write=False),
    ):
        pass
    assert refused.value.host_node == "mini"

    record_local(target.writes.node.host_db, "air", AGENT)
    assert target.local_home(AGENT) == AgentHome("air")
    reply = target.receive(
        AgentMessagePacket("mini", "air", OTHER_AGENT, INBOX_ACCEPT, _inbound("chainless"))
    )
    assert reply.action == INBOX_ACK
    assert [fact.content for fact in _facts(target)] == ["chainless"]
