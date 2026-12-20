from __future__ import annotations

import json
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import (
    DeliveryReceipt,
    DeliveryResult,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.agents.to_user.delivery.timeline_row import (
    install_timeline_row_schema,
    record_inbox_timeline_row,
)
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence

_INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT NOT NULL CHECK (delivery IN ('steer', 'queue'))
) STRICT
"""
_RECEIVED_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_inbox_received (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id) ON DELETE CASCADE,
    received_at TEXT NOT NULL
) STRICT
"""
_RECEIPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_inbox_receipts (
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
    inbox_operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (principal, operation_key)
) STRICT, WITHOUT ROWID
"""

_INBOX_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_host_inbox_delivery_id
    ON host_inbox (delivery, id)
    """,
)
_DELIVERY_BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_delivery_batch (
    input_key TEXT PRIMARY KEY CHECK (length(input_key) = 64),
    inbox_ids TEXT NOT NULL CHECK (json_valid(inbox_ids)),
    created_at TEXT NOT NULL
) STRICT
"""
_DELIVERY_INTERRUPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_delivery_interrupt_result (
    reason_inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    stopped_inbox_id INTEGER,
    stopped_turn_id TEXT,
    CHECK (stopped_turn_id IS NULL OR length(stopped_turn_id) > 0)
) STRICT
"""


def install_inbox_schema(conn: Connection) -> None:
    _ = conn.execute(_INBOX_SCHEMA)
    _ = conn.execute(_RECEIPT_SCHEMA)
    for statement in _INBOX_INDEXES:
        _ = conn.execute(statement)
    _ = conn.execute(_DELIVERY_BATCH_SCHEMA)
    _ = conn.execute(_DELIVERY_INTERRUPT_SCHEMA)
    install_timeline_row_schema(conn)


def read_receipt(
    conn: Connection, agent: UUID, principal: OriginPrincipal, operation_key: OperationKey
) -> DeliveryReceipt | None:
    operation_id = inbox_operation_id(agent, principal, operation_key)
    query = conn.execute(
        """
        WITH inbox_ids(id) AS (
            SELECT inbox_id FROM host_inbox_receipts WHERE principal = ? AND operation_key = ?
            UNION
            SELECT id FROM host_inbox WHERE inbox_operation_id = ?
        )
        SELECT inbox_ids.id, receipts.principal, receipts.operation_key,
               receipts.digest, receipts.inbox_operation_id,
               inbox.principal, inbox.inbox_operation_id,
               inbox.kind, inbox.content, inbox.payload_json, inbox.delivery
        FROM inbox_ids
        LEFT JOIN host_inbox AS inbox ON inbox.id = inbox_ids.id
        LEFT JOIN host_inbox_receipts AS receipts ON receipts.inbox_id = inbox_ids.id
        """,
        (principal.value, operation_key.value, operation_id),
    )
    match object_sequence(query.fetchall()):
        case []:
            return None
        case [row]:
            receipt = _inbound_fact(agent, row).receipt
            if receipt.inbox_operation_id != operation_id:
                raise ValueError("committed inbox fact belongs to a different operation")
            return receipt
        case _:
            raise ValueError("inbox operation has conflicting committed rows")


def read_inbound_replay(conn: Connection, request: InboundRequest) -> DeliveryResult | None:
    receipt = read_receipt(conn, request.agent, request.principal, request.operation_key)
    if receipt is None:
        return None
    if receipt.digest != request_digest(request):
        raise OperationKeyConflictError("peer request receipt has different content")
    return DeliveryResult(receipt, inserted=False)


def insert_inbound(conn: Connection, request: InboundRequest, *, digest: str) -> DeliveryReceipt:
    operation_id = inbox_operation_id(request.agent, request.principal, request.operation_key)
    query = conn.execute(
        """
        INSERT INTO host_inbox
            (inbox_operation_id, principal, kind, content, payload_json, delivery)
        VALUES (?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            operation_id,
            request.principal.value,
            request.kind,
            request.content,
            request.payload_json,
            request.delivery.value,
        ),
    )
    match object_of(query.fetchone):
        case (int() as inbox_id,):
            pass
        case _:
            raise RuntimeError("host inbox insert did not return an id")
    _ = record_inbox_timeline_row(conn, inbox_id)
    receipt = DeliveryReceipt(
        request.agent, request.principal, request.operation_key, digest, inbox_id
    )
    _ = conn.execute(
        """
        INSERT INTO host_inbox_receipts
            (principal, operation_key, digest, inbox_id, inbox_operation_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            request.principal.value,
            request.operation_key.value,
            digest,
            inbox_id,
            operation_id,
        ),
    )
    _ = conn.execute(_RECEIVED_SCHEMA)
    _ = conn.execute(
        "INSERT INTO host_inbox_received (inbox_id, received_at) "
        "VALUES (?, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))",
        (inbox_id,),
    )
    return receipt


def read_inbound_received_times(conn: Connection, inbox_ids: tuple[int, ...]) -> dict[int, str]:
    if (
        not inbox_ids
        or conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_inbox_received'"
        ).fetchone()
        is None
    ):
        return {}
    rows = conn.execute(
        "SELECT inbox_id, received_at FROM host_inbox_received "
        "WHERE inbox_id IN (SELECT value FROM json_each(?))",
        (json.dumps(inbox_ids),),
    )
    times: dict[int, str] = {}
    for row in object_sequence(rows.fetchall()):
        match row:
            case (int() as inbox_id, str() as received_at):
                times[inbox_id] = received_at
            case _:
                raise ValueError("Malformed inbox receipt timestamp")
    return times


@dataclass(frozen=True, slots=True)
class HostInboundFact:
    receipt: DeliveryReceipt
    kind: str
    content: str
    payload_json: str | None
    delivery: InboxDelivery


def read_inbound_facts(
    conn: Connection,
    agent: UUID,
    *,
    after_id: int,
    limit: int,
    before_id: int | None = None,
    descending: bool = False,
    exclude_kind: str | None = None,
) -> list[HostInboundFact]:
    if (
        type(after_id) is not int
        or not 0 <= after_id <= MAX_SEQ
        or type(limit) is not int
        or not 0 < limit <= MAX_SEQ
        or (descending and after_id != 0)
        or (
            before_id is not None
            and (not descending or type(before_id) is not int or not 0 < before_id <= MAX_SEQ)
        )
    ):
        raise ValueError("invalid inbox facts page")
    return _read_inbound_facts(
        conn,
        agent,
        after_id=after_id,
        through_id=MAX_SEQ if before_id is None else before_id - 1,
        limit=limit,
        descending=descending,
        exclude_kind=exclude_kind,
    )


def read_inbound_fact(conn: Connection, agent: UUID, inbox_id: int) -> HostInboundFact | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    rows = _read_inbound_facts(conn, agent, after_id=inbox_id - 1, through_id=inbox_id, limit=1)
    return rows[0] if rows else None


_INBOX_FACT_QUERY = """
WITH input_ids(id) AS (
    SELECT id FROM host_inbox
    WHERE id > ? AND id <= ? AND (? IS NULL OR kind <> ?) ORDER BY id {order} LIMIT ?
), receipt_ids(id) AS (
    SELECT inbox_id FROM host_inbox_receipts
    WHERE inbox_id > ? AND inbox_id <= ?
      AND (? IS NULL OR NOT EXISTS (
          SELECT 1 FROM host_inbox WHERE id = inbox_id AND kind = ?
      ))
    ORDER BY inbox_id {order} LIMIT ?
), inbox_ids(id) AS (
    SELECT id FROM input_ids
    UNION
    SELECT id FROM receipt_ids
    ORDER BY id {order} LIMIT ?
)
SELECT inbox_ids.id, receipts.principal, receipts.operation_key,
       receipts.digest, receipts.inbox_operation_id,
       inbox.principal, inbox.inbox_operation_id,
       inbox.kind, inbox.content, inbox.payload_json, inbox.delivery
FROM inbox_ids
LEFT JOIN host_inbox AS inbox ON inbox.id = inbox_ids.id
LEFT JOIN host_inbox_receipts AS receipts ON receipts.inbox_id = inbox_ids.id
ORDER BY inbox_ids.id {order}
"""
_INBOX_FACT_ASC, _INBOX_FACT_DESC = (
    _INBOX_FACT_QUERY.format(order=order) for order in ("ASC", "DESC")
)


def _read_inbound_facts(
    conn: Connection,
    agent: UUID,
    *,
    after_id: int,
    through_id: int,
    limit: int,
    descending: bool = False,
    exclude_kind: str | None = None,
) -> list[HostInboundFact]:
    if not conn.in_transaction:
        raise RuntimeError("inbox facts must share the owner snapshot transaction")
    cursor = (after_id, through_id, exclude_kind, exclude_kind, limit)
    query = _INBOX_FACT_DESC if descending else _INBOX_FACT_ASC
    rows = conn.execute(query, (*cursor, *cursor, limit))
    return [_inbound_fact(agent, row) for row in object_sequence(rows.fetchall())]


def _inbound_fact(agent: UUID, row: object) -> HostInboundFact:
    match row:
        case (
            int() as inbox_id,
            str() as principal,
            str() as key,
            str() as digest,
            str() as operation_id,
            str() as inbox_principal,
            str() as inbox_identity,
            str() as kind,
            str() as content,
            (str() | None) as payload,
            str() as delivery,
        ):
            receipt = DeliveryReceipt(
                agent,
                OriginPrincipal(principal),
                OperationKey(key),
                digest,
                inbox_id,
            )
            if receipt.inbox_operation_id != operation_id or operation_id != inbox_identity:
                raise ValueError("stored inbox operation identity does not match its receipt")
            if inbox_principal != principal:
                raise ValueError("stored inbox principal does not match its receipt")
            choice = InboxDelivery(delivery)
            request = InboundRequest(
                agent,
                receipt.principal,
                receipt.operation_key,
                kind,
                content,
                payload,
                choice,
            )
            if request_digest(request) != digest:
                raise ValueError("stored inbox request digest does not match its receipt")
            return HostInboundFact(receipt, kind, content, payload, choice)
        case _:
            raise ValueError("incomplete or malformed committed inbox and receipt pair")
