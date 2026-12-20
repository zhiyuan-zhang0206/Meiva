# meiva:link services/agent_runner/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
import logging
from collections.abc import Awaitable, Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    machine_schedule_principal,
    request_digest,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.inbox_delivery import (
    InboxDelivery,
    delivery_argument,
    effective_inbox_delivery,
)
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.db.sqlite.schemas.host import HOST_DB
from base.db.sqlite.schemas.shared import (
    AGENT_MESSAGE_OUTBOX_PENDING_INDEX_DDL,
    AGENT_MESSAGE_OUTBOX_TABLE_DDL,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence

from .agent_message_wire import (
    INBOX_ACCEPT,
    INBOX_ACCEPT_NODE,
    INBOX_ACK,
    MAX_AGENT_MESSAGE_BODY_BYTES,
    AckBody,
    AgentMessagePacket,
    PeerInbound,
)
from .host_local import HostLocalWrites

_log = logging.getLogger(__name__)

# The outbox of the node itself, in `host.db`: what a node schedule sends. Its messages carry the
# principal `machine-schedule:<node>`, which a receiving host derives from the member that sent
# the packet, never from the packet.
NODE_OUTBOX = None
type OutboxSource = UUID | None
# Pending message count by target.
type UndeliveredTarget = tuple[UUID, int]
_NOWHERE = "no host in the cluster hosts this agent"


@dataclass(frozen=True, slots=True)
class QueuedAgentMessage:
    source: OutboxSource
    target: UUID
    operation_key: OperationKey
    receipt: DeliveryReceipt | None


@dataclass(frozen=True, slots=True)
class AgentMessage:
    source: OutboxSource
    target: UUID
    operation_key: OperationKey
    kind: str
    content: str
    payload_json: str | None
    principal: OriginPrincipal
    delivery: InboxDelivery | None = None

    def as_peer_inbound(self) -> PeerInbound:
        return PeerInbound(
            agent=str(self.target),
            operation_key=self.operation_key.value,
            kind=self.kind,
            content=self.content,
            payload_json=self.payload_json,
            delivery=self.delivery,
        )

    def request(self) -> InboundRequest:
        return InboundRequest(
            self.target,
            self.principal,
            self.operation_key,
            self.kind,
            self.content,
            self.payload_json,
            **delivery_argument(self.delivery),
        )


def install_outbox(conn: Connection) -> None:
    if not _has_outbox(conn):
        _ = conn.execute(AGENT_MESSAGE_OUTBOX_TABLE_DDL)
        _ = conn.execute(AGENT_MESSAGE_OUTBOX_PENDING_INDEX_DDL)


def enqueue_message(conn: Connection, message: AgentMessage) -> QueuedAgentMessage:
    request = message.request()
    digest = request_digest(request)
    delivery = None if message.delivery is None else message.delivery.value
    _ = conn.execute(
        """
        INSERT INTO agent_message_outbox
            (operation_key, target, kind, content, payload_json, delivery, digest)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(operation_key) DO NOTHING
        """,
        (
            message.operation_key.value,
            str(message.target),
            message.kind,
            message.content,
            message.payload_json,
            delivery,
            digest,
        ),
    )
    row = conn.execute(
        "SELECT digest, inbox_id, delivery FROM agent_message_outbox WHERE operation_key = ?",
        (message.operation_key.value,),
    )
    match object_of(row.fetchone):
        case (str() as stored, None, (str() | None) as stored_delivery):
            receipt = None
        case (str() as stored, int() as inbox_id, (str() | None) as stored_delivery):
            receipt = DeliveryReceipt(
                message.target,
                request.principal,
                message.operation_key,
                stored,
                inbox_id,
            )
        case _:
            raise ValueError("invalid persisted agent message receipt")
    if stored != digest or effective_inbox_delivery(stored_delivery) is not request.delivery:
        raise OperationKeyConflictError(
            "operation key already identifies a different agent message"
        )
    return QueuedAgentMessage(message.source, message.target, message.operation_key, receipt)


def _has_outbox(conn: Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'agent_message_outbox'"
        ).fetchone()
        is not None
    )


def has_pending_messages(conn: Connection) -> bool:
    if not _has_outbox(conn):
        return False
    return (
        conn.execute("""
        SELECT 1 FROM agent_message_outbox WHERE inbox_id IS NULL LIMIT 1
    """).fetchone()
        is not None
    )


def pending_targets(conn: Connection) -> tuple[UndeliveredTarget, ...]:
    if not _has_outbox(conn):
        return ()
    rows = conn.execute(
        "SELECT target, count(*) FROM agent_message_outbox WHERE inbox_id IS NULL "
        "GROUP BY target ORDER BY target"
    )
    found: list[UndeliveredTarget] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as target, int() as count):
                found.append((parse_agent_uuid(target), count))
            case _:
                raise ValueError("invalid agent outbox target count")
    return tuple(found)


def pending_batch(
    conn: Connection, source: OutboxSource, principal: OriginPrincipal, *, limit: int
) -> list[AgentMessage]:
    rows = conn.execute(
        """
        SELECT operation_key, target, kind, content, payload_json, delivery, digest
        FROM agent_message_outbox WHERE inbox_id IS NULL
        ORDER BY last_attempt, queue_id LIMIT ?
        """,
        (limit,),
    )
    messages = [
        _pending_message(source, principal, row) for row in object_sequence(rows.fetchall())
    ]
    if messages:
        _ = conn.executemany(
            """
            UPDATE agent_message_outbox
            SET last_attempt = (SELECT max(last_attempt) + 1 FROM agent_message_outbox WHERE inbox_id IS NULL)
            WHERE operation_key = ?
            """,
            [(message.operation_key.value,) for message in messages],
        )
    return messages


def settle_message(
    conn: Connection, message: AgentMessage, receipt: DeliveryReceipt, *, ack_digest: str
) -> bool:
    result = conn.execute(
        """
        UPDATE agent_message_outbox SET inbox_id = ?, ack_digest = ?
        WHERE operation_key = ? AND digest = ? AND inbox_id IS NULL
        """,
        (
            receipt.inbox_id,
            ack_digest,
            message.operation_key.value,
            receipt.digest,
        ),
    )
    return result.rowcount == 1


def _pending_message(source: OutboxSource, principal: OriginPrincipal, row: object) -> AgentMessage:
    match row:
        case (
            str() as key,
            str() as target,
            str() as kind,
            str() as content,
            (str() | None) as payload,
            (str() | None) as delivery,
            str() as digest,
        ):
            message = AgentMessage(
                source,
                parse_agent_uuid(target),
                OperationKey(key),
                kind,
                content,
                payload,
                principal,
                None if delivery is None else InboxDelivery(delivery),
            )
            if request_digest(message.request()) == digest:
                return message
        case _:
            pass
    raise ValueError("invalid persisted agent outbox entry")


PeerMessageExchange = Callable[[AgentMessagePacket], Awaitable[AgentMessagePacket]]

_RETRYABLE = (
    NotCurrentHostError,
    NotHomeError,
    PrincipalNotAuthorizedError,
    OperationKeyConflictError,
    PeerContractError,
    ConnectionError,
)


@dataclass(frozen=True, slots=True)
class AgentHome:
    """The node that hosts an Agent."""

    node: str


class AgentLocator(Protocol):
    """Finds the node hosting an Agent this node does not host, by asking the hosts themselves."""

    async def locate(self, agent: UUID) -> AgentHome | None: ...

    def forget(self, agent: UUID) -> None: ...

    async def refresh(self) -> set[str]: ...


@dataclass(frozen=True, slots=True)
class AgentMessageBatch:
    attempted: int
    settled: int  # delivered or permanently failed


@dataclass(slots=True)
class _Sweep:
    """One batch asks the peers at most once whether any of them hosts an unlocated target."""

    answered: bool | None = None


@dataclass(frozen=True, slots=True)
class AgentMessageDelivery:
    writes: HostLocalWrites
    wake_outbox: Callable[[OutboxSource], None] | None = None
    locator: AgentLocator | None = None

    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        authorize_source: Callable[[Connection], None] | None = None,
    ) -> QueuedAgentMessage:
        agent = parse_agent_uuid(source)
        message = AgentMessage(
            agent,
            parse_agent_uuid(target),
            operation_key,
            kind,
            content,
            payload_json,
            OriginPrincipal(f"agent:{agent}"),
            delivery,
        )
        return self._enqueue(message, authorize_source)

    def enqueue_from_node(
        self,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "chat",
    ) -> QueuedAgentMessage:
        """Queue a node schedule's message in the node outbox, for a local or remote Agent."""
        message = AgentMessage(
            NODE_OUTBOX,
            parse_agent_uuid(target),
            operation_key,
            kind,
            content,
            None,
            self._principal(NODE_OUTBOX),
        )
        return self._enqueue(message, None)

    def pending(self, source: OutboxSource) -> tuple[UndeliveredTarget, ...]:
        """What an outbox (the node's, or an agent's) has not delivered, by target."""
        with self._source_transaction(source, write=False) as conn:
            return pending_targets(conn)

    def _enqueue(
        self,
        message: AgentMessage,
        authorize_source: Callable[[Connection], None] | None,
    ) -> QueuedAgentMessage:
        _ = message.as_peer_inbound().body()
        with self._source_transaction(message.source) as conn:
            if authorize_source is not None:
                authorize_source(conn)
            queued = enqueue_message(conn, message)
        if self.wake_outbox is not None and queued.receipt is None:
            self.wake_outbox(queued.source)
        return queued

    def _principal(self, source: OutboxSource) -> OriginPrincipal:
        if source is None:
            return machine_schedule_principal(self.writes.node.local_node)
        return OriginPrincipal(f"agent:{source}")

    async def dispatch_pending(
        self, source: OutboxSource, exchange: PeerMessageExchange, *, limit: int = 32
    ) -> int:
        return (await self.dispatch_batch(source, exchange, limit=limit)).settled

    async def dispatch_batch(
        self, source: OutboxSource, exchange: PeerMessageExchange, *, limit: int
    ) -> AgentMessageBatch:
        if type(limit) is not int or not 1 <= limit <= 256:
            raise ValueError("agent message dispatch limit must be between 1 and 256")
        try:
            messages = await asyncio.to_thread(
                self._pending, None if source is None else parse_agent_uuid(source), limit
            )
        except NotCurrentHostError:
            return AgentMessageBatch(0, 0)
        settled = 0
        sweep = _Sweep()
        for message in messages:
            home: AgentHome | None = None
            try:
                home = await self.home_of(message.target)
                if home is None:
                    settled += await self._without_home(message, sweep)
                    continue
                attempt = await asyncio.to_thread(self._prepare, message, home)
                if attempt.audience == self.writes.node.local_node:
                    reply = await asyncio.to_thread(self.receive, attempt)
                else:
                    reply = await exchange(attempt)
                settled += await asyncio.to_thread(self._settle_ack, message, attempt, reply)
            except _RETRYABLE:
                if home is not None and home.node != self.writes.node.local_node:
                    self.forget_home(message.target)
                continue
        return AgentMessageBatch(len(messages), settled)

    async def _without_home(self, message: AgentMessage, sweep: _Sweep) -> int:
        if not await self._hosted_nowhere(message.target, sweep):
            return 0
        return int(await asyncio.to_thread(self._fail_unroutable, message))

    def _fail_unroutable(self, message: AgentMessage) -> bool:
        with self._source_transaction(message.source) as conn:
            removed = (
                conn.execute(
                    "DELETE FROM agent_message_outbox "
                    "WHERE operation_key = ? AND digest = ? AND inbox_id IS NULL",
                    (message.operation_key.value, request_digest(message.request())),
                ).rowcount
                == 1
            )
        if removed:
            _log.warning(
                "Message delivery failed from %s to agent %s (operation %s): %s",
                message.source or self.writes.node.local_node,
                message.target,
                message.operation_key.value,
                _NOWHERE,
            )
        return removed

    async def _hosted_nowhere(self, agent: UUID, sweep: _Sweep) -> bool:
        """True only when every peer answered and none, nor this node, hosts the Agent."""
        if self.locator is not None:
            if sweep.answered is None:
                sweep.answered = not await self.locator.refresh()
            if not sweep.answered or await self.locator.locate(agent) is not None:
                return False
        return await asyncio.to_thread(self.local_home, agent) is None

    async def home_of(self, agent: UUID) -> AgentHome | None:
        """This node when it hosts the Agent, else the host the cluster directory reports."""
        local = await asyncio.to_thread(self.local_home, agent)
        if local is not None or self.locator is None:
            return local
        return await self.locator.locate(agent)

    def forget_home(self, agent: UUID) -> None:
        if self.locator is not None:
            self.locator.forget(agent)

    async def refresh_home(self, agent: UUID) -> AgentHome | None:
        """After a `not_home` answer: ask every peer again, then where the Agent lives now."""
        self.forget_home(agent)
        if self.locator is not None:
            _ = await self.locator.refresh()
        return await self.home_of(agent)

    def local_home(self, agent: UUID) -> AgentHome | None:
        """This node when its registry names it the Agent's host; None for any other Agent."""
        database = self._database(agent)
        if not database.is_file():
            return None
        with read_transaction(database, timeout_s=self.writes.node.timeout_s) as conn:
            state = self.writes.authority(conn, agent)
        local = self.writes.node.local_node
        if state.host_node != local or state.status is not AuthorityStatus.ACTIVE:
            return None
        return AgentHome(local)

    def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Accept one message for an Agent this node hosts; the peer route admitted the sender."""
        if len(packet.body) > MAX_AGENT_MESSAGE_BODY_BYTES:
            raise PeerContractError("agent message exceeds the peer body limit")
        inbound = PeerInbound.model_validate_json(packet.body)
        if packet.action == INBOX_ACCEPT:
            principal = OriginPrincipal(f"agent:{parse_agent_uuid(packet.agent)}")
        elif packet.action == INBOX_ACCEPT_NODE:
            # A node schedule of the member that sent the packet; it names the target as `agent`.
            if str(packet.agent) != inbound.agent:
                raise PeerContractError("node message packet names another target")
            principal = machine_schedule_principal(packet.sender)
        else:
            raise PeerContractError("agent message peer request has an unknown action")
        request = inbound.inbound(principal)
        host = self.writes.read_route_snapshot(request.agent).host_node
        if host != self.writes.node.local_node:
            raise NotHomeError(request.agent, host)
        if not self._database(request.agent).is_file():
            raise NotCurrentHostError("agent message recipient is inactive on this node")
        receipt = self.writes.accept(request).receipt
        body = AckBody(
            attempt=packet.attempt_digest,
            digest=receipt.digest,
            inbox_id=receipt.inbox_id,
        ).body()
        return AgentMessagePacket(
            self.writes.node.local_node, packet.sender, request.agent, INBOX_ACK, body
        )

    def _pending(self, source: OutboxSource, limit: int) -> list[AgentMessage]:
        with self._source_transaction(source, write=False) as conn:
            if not has_pending_messages(conn):
                return []
        with self._source_transaction(source) as conn:
            return pending_batch(conn, source, self._principal(source), limit=limit)

    def _prepare(self, message: AgentMessage, home: AgentHome) -> AgentMessagePacket:
        with self._source_transaction(message.source, write=False):
            self.writes.require_known_host(home.node)
        body = message.as_peer_inbound().body()
        local = self.writes.node.local_node
        if message.source is None:
            return AgentMessagePacket(local, home.node, message.target, INBOX_ACCEPT_NODE, body)
        return AgentMessagePacket(local, home.node, message.source, INBOX_ACCEPT, body)

    def _settle_ack(
        self, message: AgentMessage, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> bool:
        if (reply.action, reply.sender, reply.audience, reply.agent) != (
            INBOX_ACK,
            attempt.audience,
            self.writes.node.local_node,
            message.target,
        ):
            raise PeerContractError("agent message reply is from a different target or node")
        ack = AckBody.decode(reply.body)
        request = message.request()
        if ack.attempt != attempt.attempt_digest or ack.digest != request_digest(request):
            raise PeerContractError("agent message acknowledgement does not match the attempt")
        receipt = DeliveryReceipt(
            message.target,
            request.principal,
            request.operation_key,
            ack.digest,
            ack.inbox_id,
        )
        with self._source_transaction(message.source) as conn:
            return settle_message(conn, message, receipt, ack_digest=reply.attempt_digest)

    @contextmanager
    def _source_transaction(
        self, source: OutboxSource, *, write: bool = True
    ) -> Generator[Connection]:
        if source is None:
            with self._host_transaction(write=write) as found:
                yield found
            return
        with self.writes.node.commit_gate:
            database = self._database(source)
            if not database.is_file():
                raise NotCurrentHostError(f"no agent database for agent {source}")
            transaction = (
                self._write(database)
                if write
                else read_transaction(database, timeout_s=self.writes.node.timeout_s)
            )
            with transaction as conn:
                state = self.writes.authority(conn, source)
                if not state.writable:
                    raise NotCurrentHostError(f"agent {source} has no active local host")
                if write:
                    install_outbox(conn)
                yield conn

    @contextmanager
    def _host_transaction(self, *, write: bool) -> Generator[Connection]:
        node = self.writes.node
        with node.commit_gate:
            transaction = (
                HOST_DB.write(node.host_db, darwin=node.darwin, timeout_s=node.timeout_s)
                if write
                else HOST_DB.read(node.host_db, timeout_s=node.timeout_s)
            )
            with transaction as conn:
                yield conn

    def _database(self, agent: UUID) -> Path:
        database = self.writes.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    def _write(self, database: Path) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return write_transaction(database, darwin=node.darwin, timeout_s=node.timeout_s)
