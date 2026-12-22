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

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import (
    INBOX_ACCEPT,
    INBOX_ACCEPT_NODE,
    INBOX_ACK,
    AckBody,
    AgentMessagePacket,
    PeerInbound,
)
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    MessageNotDeliveredError,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.host.net.peer_exchange import (
    NOT_HOME_STATUS,
    PeerHTTPStatusError,
    PeerNotHomeReply,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_KEY = OperationKey("operation-1")
_GONE = UUID("0190a000-0000-7000-8000-000000000003")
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
        home = self.homes.get(agent)
        if home is None and self.silent:
            raise ConnectionError("Peer directory is incomplete")
        return home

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


def _facts(delivery: AgentMessageDelivery, agent: UUID = AGENT) -> list[HostInboundFact]:
    with AGENT_DB.read(_database(delivery, agent), timeout_s=2) as conn:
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


def _over_http(client: httpx.AsyncClient, port: int) -> AgentMessagePeerExchange:
    url = httpx.URL(f"http://127.0.0.1:{port}")
    return AgentMessagePeerExchange(client, lambda _node: url)


async def _send(
    source: AgentMessageDelivery,
    content: str,
    *,
    target: UUID = AGENT,
    key: OperationKey = _KEY,
    delivery: InboxDelivery | None = None,
) -> DeliveryReceipt:
    return await source.send(
        OTHER_AGENT, target, key, content, kind=InboxKind.PEER, delivery=delivery
    )


async def test_a_send_returns_once_the_remote_inbox_holds_the_message(tmp_path: Path) -> None:
    source, target, _ = _pair(tmp_path)
    async with _serve(target) as listener, httpx.AsyncClient(timeout=2, trust_env=False) as client:
        source = replace(source, exchange=_over_http(client, _port(listener)))

        receipt = await _send(source, "hello")

        (fact,) = _facts(target)
        assert (fact.content, fact.receipt) == ("hello", receipt)
        assert fact.receipt.principal.value == f"agent:{OTHER_AGENT}"
        # Sending the same operation again finds the same row; other content is a conflict.
        assert await _send(source, "hello") == receipt
        with pytest.raises(OperationKeyConflictError):
            _ = await _send(source, "different text")
    assert _facts(target) == [fact]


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

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    source = replace(source, exchange=exchange)
    local_key = OperationKey("local-delivery")
    _ = await _send(source, "local", target=OTHER_AGENT, key=local_key, delivery=delivery)
    _ = await _send(source, "remote", delivery=delivery)

    (local,) = _facts(source, OTHER_AGENT)
    (remote,) = _facts(target)
    assert (local.content, local.delivery) == ("local", stored)
    assert (remote.content, remote.delivery) == ("remote", stored)


async def test_an_unreachable_machine_fails_the_send_and_nothing_is_sent_later(
    tmp_path: Path,
) -> None:
    source, target, _ = _pair(tmp_path)
    async with _serve(target) as listener:
        port = _port(listener)
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        source = replace(source, exchange=_over_http(client, port))
        with pytest.raises(MessageNotDeliveredError, match=r"machine air.*cannot be reached"):
            _ = await _send(source, "hello")
    assert _facts(target) == []


async def test_a_lost_receipt_says_the_message_may_have_arrived_and_a_resend_adds_nothing(
    tmp_path: Path,
) -> None:
    source, target, _ = _pair(tmp_path)

    async def lose_reply(packet: AgentMessagePacket) -> AgentMessagePacket:
        _ = target.receive(packet)
        raise ConnectionError("response lost")

    async def valid(packet: AgentMessagePacket) -> AgentMessagePacket:
        return target.receive(packet)

    with pytest.raises(MessageNotDeliveredError, match="may have been delivered") as raised:
        _ = await _send(replace(source, exchange=lose_reply), "hello")
    assert repr(_KEY.value) in str(raised.value)
    (committed,) = _facts(target)

    assert await _send(replace(source, exchange=valid), "hello") == committed.receipt
    assert _facts(target) == [committed]


async def test_a_reply_for_another_attempt_or_from_another_node_is_no_receipt(
    tmp_path: Path,
) -> None:
    source, target, _ = _pair(tmp_path)

    async def substitute_sender(packet: AgentMessagePacket) -> AgentMessagePacket:
        return replace(target.receive(packet), sender="laptop-air")

    async def substitute_attempt(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        incorrect = AckBody.decode(reply.body).model_copy(update={"attempt": "0" * 64})
        return AgentMessagePacket("air", "mini", AGENT, INBOX_ACK, incorrect.body())

    for exchange in (substitute_sender, substitute_attempt):
        with pytest.raises(MessageNotDeliveredError, match="may have been delivered"):
            _ = await _send(replace(source, exchange=exchange), "secure")
    assert len(_facts(target)) == 1


async def test_a_target_no_machine_hosts_is_told_apart_from_a_silent_machine(
    tmp_path: Path,
) -> None:
    source, _, directory = _pair(tmp_path)
    directory.silent.add("ubuntu")
    with pytest.raises(MessageNotDeliveredError, match="cannot tell which machine"):
        _ = await _send(source, "hello", target=_GONE)
    directory.silent.clear()
    with pytest.raises(MessageNotDeliveredError, match=f"no machine hosts agent {_GONE}"):
        _ = await _send(source, "hello", target=_GONE)


async def test_only_an_agent_hosted_here_with_a_live_claim_can_send(tmp_path: Path) -> None:
    source, target, _ = _pair(tmp_path)

    def refuse(_conn: sqlite3.Connection) -> None:
        raise PermissionError("caller is gone")

    with pytest.raises(PermissionError, match="caller is gone"):
        _ = await source.send(
            OTHER_AGENT, AGENT, _KEY, "x", kind=InboxKind.PEER, authorize_source=refuse
        )
    record_host(
        source.writes.node.host_db, OTHER_AGENT, "air", local_node=source.writes.node.local_node
    )
    with pytest.raises(NotCurrentHostError):
        _ = await _send(source, "moved")
    assert _facts(target) == []


async def test_a_moved_target_is_located_again_once(tmp_path: Path) -> None:
    source, target, directory = _pair(tmp_path)
    source = replace(
        source,
        writes=replace(
            source.writes,
            node=replace(source.writes.node, known_hosts=frozenset({"mini", "air", "laptop-air"})),
        ),
    )
    successor = _delivery(tmp_path / "laptop-air", "laptop-air")
    _move(target, successor)
    addressed: list[str] = []

    async with _serve(target) as old, _serve(successor) as new:
        ports = {"air": _port(old), "laptop-air": _port(new)}
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:

            async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
                addressed.append(packet.audience)
                try:
                    return await _over_http(client, ports[packet.audience])(packet)
                finally:
                    directory.homes[AGENT] = AgentHome("laptop-air")

            receipt = await _send(replace(source, exchange=exchange), "moving target")
            assert addressed == ["air", "laptop-air"]
            assert [fact.receipt for fact in _facts(successor)] == [receipt]

            directory.homes[AGENT] = AgentHome("air")
            addressed.clear()

            async def stale(packet: AgentMessagePacket) -> AgentMessagePacket:
                addressed.append(packet.audience)
                return await _over_http(client, ports[packet.audience])(packet)

            with pytest.raises(MessageNotDeliveredError, match="is moving between machines"):
                _ = await _send(replace(source, exchange=stale), "stale", key=OperationKey("k2"))
    assert addressed == ["air", "air"]


def test_peer_inbound_rejects_an_unknown_delivery() -> None:
    body = json.dumps(
        {
            "agent": str(AGENT),
            "operation_key": "unknown-delivery",
            "kind": "peer",
            "content": "hi",
            "payload_json": None,
            "delivery": "later",
        }
    ).encode()
    with pytest.raises(ValidationError):
        _ = PeerInbound.model_validate_json(body)


def test_ordinary_commit_hints_once_and_managed_wake_still_handles_replay(tmp_path: Path) -> None:
    _, target, _ = _pair(tmp_path)
    hints: list[UUID] = []
    wakes: list[UUID] = []

    class Wake:
        def wake(self, agent: UUID) -> None:
            wakes.append(agent)

    writes = replace(target.writes, waker=Wake(), hint_client=hints.append)
    request = InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), _KEY, InboxKind.PEER, "hello"
    )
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
        b'"kind":"peer","content":"hi","payload_json":null}'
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


@pytest.mark.parametrize(
    ("action", "kind"),
    [(INBOX_ACCEPT, InboxKind.USER), (INBOX_ACCEPT_NODE, InboxKind.PEER)],
)
def test_another_host_cannot_send_a_kind_its_sender_does_not_produce(
    tmp_path: Path, action: str, kind: InboxKind
) -> None:
    target = _delivery(tmp_path / "air", "air")
    origin = OTHER_AGENT if action == INBOX_ACCEPT else AGENT
    packet = AgentMessagePacket("mini", "air", origin, action, _inbound("forged", kind))
    with pytest.raises(PeerContractError, match="cannot use"):
        _ = target.receive(packet)


@pytest.mark.parametrize("action", [INBOX_ACCEPT, INBOX_ACCEPT_NODE])
async def test_moved_agent_accept_returns_not_home(tmp_path: Path, action: str) -> None:
    target = _delivery(tmp_path / "air", "air")
    record_host(target.writes.node.host_db, AGENT, "laptop-air", local_node="air")
    origin = OTHER_AGENT if action == INBOX_ACCEPT else AGENT
    kind = InboxKind.PEER if action == INBOX_ACCEPT else InboxKind.SCHEDULE
    packet = AgentMessagePacket("mini", "air", origin, action, _inbound("moved", kind))
    async with _serve(target) as listener, httpx.AsyncClient(timeout=2, trust_env=False) as client:
        url = httpx.URL(f"http://127.0.0.1:{_port(listener)}")
        exchange = AgentMessagePeerExchange(client, lambda _node: url)
        with pytest.raises(PeerHTTPStatusError) as refused:
            _ = await exchange(packet)
        assert refused.value.status == NOT_HOME_STATUS
        assert PeerNotHomeReply.model_validate_json(refused.value.body).host == "laptop-air"


def _inbound(key: str, kind: InboxKind = InboxKind.PEER) -> bytes:
    fields = {"agent": str(AGENT), "operation_key": key, "kind": kind.value, "content": key}
    return json.dumps({**fields, "payload_json": None}).encode()


def test_an_agent_without_authority_tables_is_hosted_by_its_registry_row(
    tmp_path: Path,
) -> None:
    target = _delivery(tmp_path / "air", "air")
    database = _database(target, AGENT)
    database.parent.mkdir()
    target.writes.activate(AGENT)
    host_db = target.writes.node.host_db
    record_host(host_db, AGENT, "mini", local_node="air")
    assert target.local_home(AGENT) is None
    with (
        pytest.raises(NotHomeError) as refused,
        target.writes.local_turn_transaction(AGENT, write=False),
    ):
        pass
    assert refused.value.host == "mini"

    record_local(target.writes.node.host_db, "air", AGENT)
    assert target.local_home(AGENT) == AgentHome("air")
    reply = target.receive(
        AgentMessagePacket("mini", "air", OTHER_AGENT, INBOX_ACCEPT, _inbound("chainless"))
    )
    assert reply.action == INBOX_ACK
    assert [fact.content for fact in _facts(target)] == ["chainless"]
