from __future__ import annotations

from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.host.boundary.untyped import object_of

_INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT
) STRICT
"""
_RECEIPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_inbox_receipts (
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 0),
    digest TEXT NOT NULL,
    inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
    PRIMARY KEY (principal, operation_key)
) STRICT, WITHOUT ROWID
"""


def install_inbox_schema(conn: Connection) -> None:
    _ = conn.execute(_INBOX_SCHEMA)
    _ = conn.execute(_RECEIPT_SCHEMA)


def read_receipt(
    conn: Connection, agent: UUID, principal: OriginPrincipal, operation_key: OperationKey
) -> DeliveryReceipt | None:
    query = conn.execute(
        """
        SELECT generation, digest, inbox_id
        FROM owner_inbox_receipts
        WHERE principal = ? AND operation_key = ?
        """,
        (principal.value, operation_key.value),
    )
    match object_of(query.fetchone):
        case None:
            return None
        case (int() as generation, str() as digest, int() as inbox_id):
            return DeliveryReceipt(agent, generation, principal, operation_key, digest, inbox_id)
        case _:
            raise ValueError("invalid owner inbox receipt row")


def insert_inbound(
    conn: Connection, request: InboundRequest, *, generation: int, digest: str
) -> DeliveryReceipt:
    query = conn.execute(
        """
        INSERT INTO owner_inbox (principal, kind, content, payload_json)
        VALUES (?, ?, ?, ?)
        RETURNING id
        """,
        (request.principal.value, request.kind, request.content, request.payload_json),
    )
    match object_of(query.fetchone):
        case (int() as inbox_id,):
            pass
        case _:
            raise RuntimeError("owner inbox insert did not return an id")
    _ = conn.execute(
        """
        INSERT INTO owner_inbox_receipts
            (principal, operation_key, generation, digest, inbox_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (request.principal.value, request.operation_key.value, generation, digest, inbox_id),
    )
    return DeliveryReceipt(
        request.agent, generation, request.principal, request.operation_key, digest, inbox_id
    )
