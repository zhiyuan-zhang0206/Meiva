from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import (
    DeliveryReceipt,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence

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
    inbox_operation_id TEXT NOT NULL UNIQUE,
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
        SELECT generation, digest, inbox_id, inbox_operation_id
        FROM owner_inbox_receipts
        WHERE principal = ? AND operation_key = ?
        """,
        (principal.value, operation_key.value),
    )
    match object_of(query.fetchone):
        case None:
            return None
        case (int() as generation, str() as digest, int() as inbox_id, str() as operation_id):
            receipt = DeliveryReceipt(agent, generation, principal, operation_key, digest, inbox_id)
            _check_operation_id(receipt, operation_id)
            return receipt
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
    receipt = DeliveryReceipt(
        request.agent, generation, request.principal, request.operation_key, digest, inbox_id
    )
    _ = conn.execute(
        """
        INSERT INTO owner_inbox_receipts
            (principal, operation_key, generation, digest, inbox_id, inbox_operation_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            request.principal.value,
            request.operation_key.value,
            generation,
            digest,
            inbox_id,
            receipt.inbox_operation_id,
        ),
    )
    return receipt


@dataclass(frozen=True, slots=True)
class OwnerInboundFact:
    receipt: DeliveryReceipt
    kind: str
    content: str
    payload_json: str | None


def _check_operation_id(receipt: DeliveryReceipt, stored: str) -> None:
    if receipt.inbox_operation_id != stored:
        raise ValueError("stored inbox operation identity does not match its receipt")


def read_inbound_facts(
    conn: Connection, agent: UUID, *, after_id: int, limit: int
) -> list[OwnerInboundFact]:
    if (
        type(after_id) is not int
        or not 0 <= after_id <= MAX_SEQ
        or type(limit) is not int
        or not 0 < limit <= MAX_SEQ
    ):
        raise ValueError("invalid inbox facts page")
    return _read_inbound_facts(conn, agent, after_id=after_id, through_id=MAX_SEQ, limit=limit)


def read_inbound_fact(conn: Connection, agent: UUID, inbox_id: int) -> OwnerInboundFact | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    rows = _read_inbound_facts(conn, agent, after_id=inbox_id - 1, through_id=inbox_id, limit=1)
    return rows[0] if rows else None


def _read_inbound_facts(
    conn: Connection, agent: UUID, *, after_id: int, through_id: int, limit: int
) -> list[OwnerInboundFact]:
    if not conn.in_transaction:
        raise RuntimeError("inbox facts must share the owner snapshot transaction")
    rows = conn.execute(
        """
        SELECT inbox.id, receipts.principal, receipts.operation_key,
               receipts.generation, receipts.digest, receipts.inbox_operation_id,
               inbox.kind, inbox.content, inbox.payload_json
        FROM owner_inbox AS inbox
        JOIN owner_inbox_receipts AS receipts ON receipts.inbox_id = inbox.id
        WHERE inbox.id > ? AND inbox.id <= ?
        ORDER BY inbox.id LIMIT ?
        """,
        (after_id, through_id, limit),
    )
    return [_inbound_fact(agent, row) for row in object_sequence(rows.fetchall())]


def _inbound_fact(agent: UUID, row: object) -> OwnerInboundFact:
    match row:
        case (
            int() as inbox_id,
            str() as principal,
            str() as key,
            int() as generation,
            str() as digest,
            str() as operation_id,
            str() as kind,
            str() as content,
            (str() | None) as payload,
        ):
            receipt = DeliveryReceipt(
                agent,
                generation,
                OriginPrincipal(principal),
                OperationKey(key),
                digest,
                inbox_id,
            )
            _check_operation_id(receipt, operation_id)
            return OwnerInboundFact(receipt, kind, content, payload)
        case _:
            raise ValueError("invalid committed owner inbox fact")
