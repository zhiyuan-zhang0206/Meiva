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
    AgentFrozenError,
    DeliveryReceipt,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
    machine_schedule_principal,
    request_digest,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.generation import PLACEMENT_GENERATION
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError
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
# What an outbox has not delivered, by target: the count and, once dead-lettered, the reason
# (None while the outbox still retries).
type UndeliveredTarget = tuple[UUID, int, str | None]
# Hands one message to the inbox of the external agent with the target's UUID: the inbox id, or
# None when no external agent has that UUID.
type ExternalInbox = Callable[[UUID, OriginPrincipal, str, OperationKey], int | None]
_NOWHERE = "no host in the cluster hosts this agent and no external agent has its id"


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

    def as_peer_inbound(self) -> PeerInbound:
        return PeerInbound(
            agent=str(self.target),
            routed_generation=PLACEMENT_GENERATION,
            operation_key=self.operation_key.value,
            kind=self.kind,
            content=self.content,
            payload_json=self.payload_json,
        )

    def request(self) -> InboundRequest:
        return InboundRequest(
            self.target,
            0,
            self.principal,
            self.operation_key,
            self.kind,
            self.content,
            self.payload_json,
        )


# meiva:note
# When a message entered its outbox and when the target's host acknowledged it, by the sending
# host's SQLite clock (the clock `host_inbox_received` uses). An outbox created before the columns
# gains them in place; its older rows keep NULL ("unknown"), and an older release ignores them.
_OUTBOX_ADDED_COLUMNS = ("enqueued_at", "delivered_at")


def install_outbox(conn: Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_message_outbox (
            queue_id INTEGER PRIMARY KEY,
            operation_key TEXT NOT NULL UNIQUE,
            target TEXT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            payload_json TEXT,
            digest TEXT NOT NULL,
            last_attempt INTEGER NOT NULL DEFAULT 0,
            receipt_generation INTEGER CHECK (receipt_generation >= 0),
            inbox_id INTEGER CHECK (inbox_id > 0),
            ack_digest TEXT,
            enqueued_at TEXT,
            delivered_at TEXT,
            CHECK ((receipt_generation IS NULL) = (inbox_id IS NULL)),
            CHECK ((receipt_generation IS NULL) = (ack_digest IS NULL))
        ) STRICT
    """)
    for column in _OUTBOX_ADDED_COLUMNS:
        if (
            object_of(
                conn.execute(
                    "SELECT 1 FROM pragma_table_info('agent_message_outbox') WHERE name = ?",
                    (column,),
                ).fetchone
            )
            is None
        ):
            _ = conn.execute(f"ALTER TABLE agent_message_outbox ADD COLUMN {column} TEXT")
    _ = conn.execute("""
        CREATE INDEX IF NOT EXISTS agent_message_outbox_pending
        ON agent_message_outbox (last_attempt, queue_id) WHERE inbox_id IS NULL
    """)
    # A message no host or external agent can take: moved here with its reason, never retried.
    # It stays listed until an operator deletes the row.
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_message_dead_letter (
            operation_key TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            payload_json TEXT,
            digest TEXT NOT NULL,
            reason TEXT NOT NULL
        ) STRICT
    """)


def enqueue_message(conn: Connection, message: AgentMessage) -> QueuedAgentMessage:
    request = message.request()
    digest = request_digest(request)
    _ = conn.execute(
        """
        INSERT INTO agent_message_outbox
            (operation_key, target, kind, content, payload_json, digest, enqueued_at)
        VALUES (?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
        ON CONFLICT(operation_key) DO NOTHING
        """,
        (
            message.operation_key.value,
            str(message.target),
            message.kind,
            message.content,
            message.payload_json,
            digest,
        ),
    )
    row = conn.execute(
        "SELECT digest, receipt_generation, inbox_id FROM agent_message_outbox WHERE operation_key = ?",
        (message.operation_key.value,),
    )
    match object_of(row.fetchone):
        case (str() as stored, None, None):
            receipt = None
        case (str() as stored, int() as generation, int() as inbox_id):
            receipt = DeliveryReceipt(
                message.target,
                generation,
                request.principal,
                message.operation_key,
                stored,
                inbox_id,
            )
        case _:
            raise ValueError("invalid persisted agent message receipt")
    if stored != digest:
        raise OperationKeyConflictError(
            "operation key already identifies a different agent message"
        )
    return QueuedAgentMessage(message.source, message.target, message.operation_key, receipt)


def _has_table(conn: Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?"
    return object_of(conn.execute(query, (name,)).fetchone) is not None


def has_pending_messages(conn: Connection) -> bool:
    if not _has_table(conn, "agent_message_outbox"):
        return False
    return (
        conn.execute("""
        SELECT 1 FROM agent_message_outbox WHERE inbox_id IS NULL LIMIT 1
    """).fetchone()
        is not None
    )


def pending_targets(conn: Connection) -> tuple[UndeliveredTarget, ...]:
    """Each target the outbox has not delivered to: still retried, then dead-lettered."""
    queries: list[str] = []
    if has_pending_messages(conn):
        queries.append(
            "SELECT target, count(*), NULL FROM agent_message_outbox WHERE inbox_id IS NULL "
            "GROUP BY target ORDER BY target"
        )
    if _has_table(conn, "agent_message_dead_letter"):
        queries.append(
            "SELECT target, count(*), reason FROM agent_message_dead_letter "
            "GROUP BY target, reason ORDER BY target, reason"
        )
    found: list[UndeliveredTarget] = []
    for query in queries:
        for row in object_sequence(conn.execute(query).fetchall()):
            match row:
                case (str() as target, int() as count, (str() | None) as reason):
                    found.append((parse_agent_uuid(target), count, reason))
                case _:
                    raise ValueError("invalid agent outbox target count")
    return tuple(found)


def pending_batch(
    conn: Connection, source: OutboxSource, principal: OriginPrincipal, *, limit: int
) -> list[AgentMessage]:
    rows = conn.execute(
        """
        SELECT operation_key, target, kind, content, payload_json, digest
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
        UPDATE agent_message_outbox SET receipt_generation = ?, inbox_id = ?, ack_digest = ?,
            delivered_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
        WHERE operation_key = ? AND digest = ? AND inbox_id IS NULL
        """,
        (
            receipt.generation,
            receipt.inbox_id,
            ack_digest,
            message.operation_key.value,
            receipt.digest,
        ),
    )
    return result.rowcount == 1


def dead_letter(conn: Connection, message: AgentMessage, reason: str) -> bool:
    """Move an undelivered message out of the outbox, with the reason it can never arrive."""
    key = message.operation_key.value
    _ = conn.execute(
        """
        INSERT INTO agent_message_dead_letter
            (operation_key, target, kind, content, payload_json, digest, reason)
        SELECT operation_key, target, kind, content, payload_json, digest, ?
        FROM agent_message_outbox WHERE operation_key = ? AND inbox_id IS NULL
        ON CONFLICT(operation_key) DO UPDATE SET reason = excluded.reason
        """,
        (reason, key),
    )
    removed = conn.execute(
        "DELETE FROM agent_message_outbox WHERE operation_key = ? AND inbox_id IS NULL", (key,)
    )
    return removed.rowcount == 1


def _pending_message(source: OutboxSource, principal: OriginPrincipal, row: object) -> AgentMessage:
    match row:
        case (
            str() as key,
            str() as target,
            str() as kind,
            str() as content,
            (str() | None) as payload,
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
            )
            if request_digest(message.request()) == digest:
                return message
        case _:
            pass
    raise ValueError("invalid persisted agent outbox entry")


PeerMessageExchange = Callable[[AgentMessagePacket], Awaitable[AgentMessagePacket]]

_RETRYABLE = (
    AgentFrozenError,
    NotCurrentHostError,
    StaleHostRouteError,
    UnprovenFutureHostError,
    PrincipalNotAuthorizedError,
    OperationKeyConflictError,
    PeerContractError,
    ConnectionError,
)


@dataclass(frozen=True, slots=True)
class AgentHome:
    """The node that hosts an Agent and the placement generation it hosts the Agent at."""

    node: str
    generation: int


class AgentLocator(Protocol):
    """Finds the node hosting an Agent this node does not host, by asking the hosts themselves."""

    async def locate(self, agent: UUID) -> AgentHome | None: ...

    def forget(self, agent: UUID) -> None: ...

    async def refresh(self) -> set[str]: ...


@dataclass(frozen=True, slots=True)
class AgentMessageBatch:
    attempted: int
    settled: int  # delivered, or dead-lettered: nothing left to retry


@dataclass(slots=True)
class ExternalInboxRoute:
    """The external agents' inbox, bound once the host's external MCP bridge exists.

    Delivery is built before the bridge; until it binds, a message for an Agent no host reports
    keeps waiting in its outbox.
    """

    deliver: ExternalInbox | None = None


@dataclass(slots=True)
class _Sweep:
    """One batch asks the peers at most once whether any of them hosts an unlocated target."""

    answered: bool | None = None


@dataclass(frozen=True, slots=True)
class AgentMessageDelivery:
    writes: HostLocalWrites
    wake_outbox: Callable[[OutboxSource], None] | None = None
    locator: AgentLocator | None = None
    external: ExternalInboxRoute | None = None

    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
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
        )
        return self._enqueue(message, authorize_source)

    def enqueue_from_node(
        self, target: UUID, operation_key: OperationKey, content: str, *, kind: str = "chat"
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
        with self._source_transaction(source, write=False) as (conn, _):
            return pending_targets(conn)

    def _enqueue(
        self,
        message: AgentMessage,
        authorize_source: Callable[[Connection], None] | None,
    ) -> QueuedAgentMessage:
        _ = message.as_peer_inbound().body()
        with self._source_transaction(message.source) as (conn, _):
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
        except (AgentFrozenError, NotCurrentHostError):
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
        """An external agent's inbox takes the message; one no host or peer knows dead-letters it."""
        if await asyncio.to_thread(self._to_external, message):
            return 1
        if not await self._hosted_nowhere(message.target, sweep):
            return 0
        _log.warning("Dead-lettering agent message to %s: %s", message.target, _NOWHERE)
        return int(await asyncio.to_thread(self._dead_letter, message, _NOWHERE))

    def _dead_letter(self, message: AgentMessage, reason: str) -> bool:
        with self._source_transaction(message.source) as (conn, _):
            return dead_letter(conn, message, reason)

    def _to_external(self, message: AgentMessage) -> bool:
        if self.external is None:
            return False
        deliver = self.external.deliver
        if deliver is None:
            raise ConnectionError("the external agent inbox is not bound yet")
        inbox_id = deliver(
            message.target, message.principal, message.content, message.operation_key
        )
        if inbox_id is None:
            return False
        request = message.request()
        digest = request_digest(request)
        receipt = DeliveryReceipt(
            message.target,
            PLACEMENT_GENERATION,
            request.principal,
            request.operation_key,
            digest,
            inbox_id,
        )
        with self._source_transaction(message.source) as (conn, _):
            return settle_message(conn, message, receipt, ack_digest=digest)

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
        if state.host_node != local or state.status not in {
            AuthorityStatus.ACTIVE,
            AuthorityStatus.FROZEN,
        }:
            return None
        return AgentHome(local, PLACEMENT_GENERATION)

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
        if self.local_home(request.agent) is None:
            raise NotCurrentHostError("agent message recipient is not hosted on this node")
        receipt = self.writes.accept(request).receipt
        body = AckBody(
            attempt=packet.attempt_digest,
            digest=receipt.digest,
            receipt_generation=PLACEMENT_GENERATION,
            inbox_id=receipt.inbox_id,
        ).body()
        return AgentMessagePacket(
            self.writes.node.local_node, packet.sender, request.agent, INBOX_ACK, body
        )

    def _pending(self, source: OutboxSource, limit: int) -> list[AgentMessage]:
        with self._source_transaction(source, write=False) as (conn, _):
            if not has_pending_messages(conn):
                return []
        with self._source_transaction(source) as (conn, _):
            return pending_batch(conn, source, self._principal(source), limit=limit)

    def _prepare(self, message: AgentMessage, home: AgentHome) -> AgentMessagePacket:
        with self._source_transaction(message.source, write=False) as (_, trust):
            _ = trust.require_active(home.node)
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
            PLACEMENT_GENERATION,
            request.principal,
            request.operation_key,
            ack.digest,
            ack.inbox_id,
        )
        with self._source_transaction(message.source) as (conn, _):
            return settle_message(conn, message, receipt, ack_digest=reply.attempt_digest)

    @contextmanager
    def _source_transaction(
        self, source: OutboxSource, *, write: bool = True
    ) -> Generator[tuple[Connection, ClusterTrust]]:
        if source is None:
            with self._node_transaction(write=write) as found:
                yield found
            return
        with self.writes.node.commit_gate:
            trust = self.writes.read_membership_snapshot()
            database = self._database(source)
            if not database.is_file():
                raise NotCurrentHostError(f"no committed placement for agent {source}")
            transaction = (
                self._write(database)
                if write
                else read_transaction(database, timeout_s=self.writes.node.timeout_s)
            )
            with transaction as conn:
                state = self.writes.authority(conn, source)
                if (
                    state.status is AuthorityStatus.FROZEN
                    and state.host_node == self.writes.node.local_node
                ):
                    raise AgentFrozenError(f"agent {source} is frozen for transfer")
                if not state.writable:
                    raise NotCurrentHostError(f"agent {source} has no active local host")
                if write:
                    install_outbox(conn)
                yield conn, trust

    @contextmanager
    def _node_transaction(self, *, write: bool) -> Generator[tuple[Connection, ClusterTrust]]:
        node = self.writes.node
        with node.commit_gate:
            trust = self.writes.read_membership_snapshot()
            transaction = (
                self._write(node.node_database)
                if write
                else read_transaction(node.node_database, timeout_s=node.timeout_s)
            )
            with transaction as conn:
                if write:
                    install_outbox(conn)
                yield conn, trust

    def _database(self, agent: UUID) -> Path:
        database = self.writes.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    def _write(self, database: Path) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return write_transaction(database, darwin=node.darwin, timeout_s=node.timeout_s)
