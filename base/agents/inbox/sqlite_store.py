from __future__ import annotations

import json
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import (
    DeliveryReceipt,
    DeliveryResult,
    InboundRequest,
    LegacyOperatorRetryError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.api_contracts.runtime_event import MAX_SEQ
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence

_INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT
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
    generation INTEGER NOT NULL CHECK (generation >= 0),
    digest TEXT NOT NULL,
    inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
    inbox_operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (principal, operation_key)
) STRICT, WITHOUT ROWID
"""


def install_inbox_schema(conn: Connection) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute(_INBOX_SCHEMA)
    _ = conn.execute(_RECEIPT_SCHEMA)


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
               receipts.generation, receipts.digest, receipts.inbox_operation_id,
               inbox.principal, inbox.inbox_operation_id,
               inbox.kind, inbox.content, inbox.payload_json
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


def insert_inbound(
    conn: Connection, request: InboundRequest, *, generation: int, digest: str
) -> DeliveryReceipt:
    if (
        request.kind == "chat"
        and request.principal.value.startswith("operator:")
        and not _is_node_operator_chat_key(request.operation_key.value)
    ):
        raise LegacyOperatorRetryError("new operator chat requires a current Node operation key")
    operation_id = inbox_operation_id(request.agent, request.principal, request.operation_key)
    query = conn.execute(
        """
        INSERT INTO host_inbox (inbox_operation_id, principal, kind, content, payload_json)
        VALUES (?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            operation_id,
            request.principal.value,
            request.kind,
            request.content,
            request.payload_json,
        ),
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
        INSERT INTO host_inbox_receipts
            (principal, operation_key, generation, digest, inbox_id, inbox_operation_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            request.principal.value,
            request.operation_key.value,
            generation,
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


def _is_node_operator_chat_key(key: str) -> bool:
    try:
        identifier = UUID(key.removeprefix(NODE_SEND_OPERATION_PREFIX))
    except ValueError:
        return False
    return identifier.version == 4 and key == f"{NODE_SEND_OPERATION_PREFIX}{identifier}"


@dataclass(frozen=True, slots=True)
class HostInboundFact:
    receipt: DeliveryReceipt
    kind: str
    content: str
    payload_json: str | None


def read_inbound_facts(
    conn: Connection,
    agent: UUID,
    *,
    after_id: int,
    limit: int,
    before_id: int | None = None,
    descending: bool = False,
    generation: int | None = None,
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
        generation=generation,
    )


def read_inbound_fact(conn: Connection, agent: UUID, inbox_id: int) -> HostInboundFact | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    rows = _read_inbound_facts(conn, agent, after_id=inbox_id - 1, through_id=inbox_id, limit=1)
    return rows[0] if rows else None


_INBOX_FACT_QUERY = """
WITH input_ids(id) AS (
    SELECT id FROM host_inbox
    WHERE id > ? AND id <= ? {inbox_generation} ORDER BY id {order} LIMIT ?
), receipt_ids(id) AS (
    SELECT inbox_id FROM host_inbox_receipts
    WHERE inbox_id > ? AND inbox_id <= ? {receipt_generation} ORDER BY inbox_id {order} LIMIT ?
), inbox_ids(id) AS (
    SELECT id FROM input_ids
    UNION
    SELECT id FROM receipt_ids
    ORDER BY id {order} LIMIT ?
)
SELECT inbox_ids.id, receipts.principal, receipts.operation_key,
       receipts.generation, receipts.digest, receipts.inbox_operation_id,
       inbox.principal, inbox.inbox_operation_id,
       inbox.kind, inbox.content, inbox.payload_json
FROM inbox_ids
LEFT JOIN host_inbox AS inbox ON inbox.id = inbox_ids.id
LEFT JOIN host_inbox_receipts AS receipts ON receipts.inbox_id = inbox_ids.id
ORDER BY inbox_ids.id {order}
"""
_INBOX_FACT_ASC, _INBOX_FACT_DESC = (
    _INBOX_FACT_QUERY.format(order=order, inbox_generation="", receipt_generation="")
    for order in ("ASC", "DESC")
)
_INBOX_GENERATION_ASC, _INBOX_GENERATION_DESC = (
    _INBOX_FACT_QUERY.format(
        order=order,
        inbox_generation="AND EXISTS (SELECT 1 FROM host_inbox_receipts "
        "WHERE inbox_id = host_inbox.id AND generation = ?)",
        receipt_generation="AND generation = ?",
    )
    for order in ("ASC", "DESC")
)


def _read_inbound_facts(
    conn: Connection,
    agent: UUID,
    *,
    after_id: int,
    through_id: int,
    limit: int,
    descending: bool = False,
    generation: int | None = None,
) -> list[HostInboundFact]:
    if not conn.in_transaction:
        raise RuntimeError("inbox facts must share the owner snapshot transaction")
    if generation is not None and (type(generation) is not int or not 0 <= generation <= MAX_SEQ):
        raise ValueError("invalid inbox generation")
    cursor = (after_id, through_id)
    if generation is None:
        query = _INBOX_FACT_DESC if descending else _INBOX_FACT_ASC
        parameters = (*cursor, limit, *cursor, limit, limit)
    else:
        query = _INBOX_GENERATION_DESC if descending else _INBOX_GENERATION_ASC
        parameters = (*cursor, generation, limit, *cursor, generation, limit, limit)
    rows = conn.execute(query, parameters)
    return [_inbound_fact(agent, row) for row in object_sequence(rows.fetchall())]


def _inbound_fact(agent: UUID, row: object) -> HostInboundFact:
    match row:
        case (
            int() as inbox_id,
            str() as principal,
            str() as key,
            int() as generation,
            str() as digest,
            str() as operation_id,
            str() as inbox_principal,
            str() as inbox_identity,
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
            if receipt.inbox_operation_id != operation_id or operation_id != inbox_identity:
                raise ValueError("stored inbox operation identity does not match its receipt")
            if inbox_principal != principal:
                raise ValueError("stored inbox principal does not match its receipt")
            request = InboundRequest(
                agent, generation, receipt.principal, receipt.operation_key, kind, content, payload
            )
            if request_digest(request) != digest:
                raise ValueError("stored inbox request digest does not match its receipt")
            return HostInboundFact(receipt, kind, content, payload)
        case _:
            raise ValueError("incomplete or malformed committed inbox and receipt pair")
