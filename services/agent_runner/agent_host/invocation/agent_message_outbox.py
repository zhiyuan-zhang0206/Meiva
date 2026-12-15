from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    request_digest,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.host.boundary.untyped import object_of, object_sequence

from .agent_message_wire import PeerInbound


@dataclass(frozen=True, slots=True)
class QueuedAgentMessage:
    source: UUID
    target: UUID
    operation_key: OperationKey
    receipt: DeliveryReceipt | None


@dataclass(frozen=True, slots=True)
class AgentMessage:
    source: UUID
    target: UUID
    operation_key: OperationKey
    kind: str
    content: str
    payload_json: str | None

    def as_peer_inbound(self, generation: int) -> PeerInbound:
        return PeerInbound(
            agent=str(self.target),
            routed_generation=generation,
            operation_key=self.operation_key.value,
            kind=self.kind,
            content=self.content,
            payload_json=self.payload_json,
        )

    def request(self) -> InboundRequest:
        return InboundRequest(
            self.target,
            0,
            OriginPrincipal(f"agent:{self.source}"),
            self.operation_key,
            self.kind,
            self.content,
            self.payload_json,
        )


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
            CHECK ((receipt_generation IS NULL) = (inbox_id IS NULL)),
            CHECK ((receipt_generation IS NULL) = (ack_digest IS NULL))
        ) STRICT
    """)
    _ = conn.execute("""
        CREATE INDEX IF NOT EXISTS agent_message_outbox_pending
        ON agent_message_outbox (last_attempt, queue_id) WHERE inbox_id IS NULL
    """)


def enqueue_message(conn: Connection, message: AgentMessage) -> QueuedAgentMessage:
    request = message.request()
    digest = request_digest(request)
    _ = conn.execute(
        """
        INSERT INTO agent_message_outbox (operation_key, target, kind, content, payload_json, digest)
        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(operation_key) DO NOTHING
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


def has_pending_messages(conn: Connection) -> bool:
    if (
        conn.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'agent_message_outbox'
    """).fetchone()
        is None
    ):
        return False
    return (
        conn.execute("""
        SELECT 1 FROM agent_message_outbox WHERE inbox_id IS NULL LIMIT 1
    """).fetchone()
        is not None
    )


def pending_batch(conn: Connection, source: UUID, *, limit: int) -> list[AgentMessage]:
    rows = conn.execute(
        """
        SELECT operation_key, target, kind, content, payload_json, digest
        FROM agent_message_outbox WHERE inbox_id IS NULL
        ORDER BY last_attempt, queue_id LIMIT ?
        """,
        (limit,),
    )
    messages = [_pending_message(source, row) for row in object_sequence(rows.fetchall())]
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
        UPDATE agent_message_outbox SET receipt_generation = ?, inbox_id = ?, ack_digest = ?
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


def _pending_message(source: UUID, row: object) -> AgentMessage:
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
                source, parse_agent_uuid(target), OperationKey(key), kind, content, payload
            )
            if request_digest(message.request()) == digest:
                return message
        case _:
            pass
    raise ValueError("invalid persisted agent outbox entry")
