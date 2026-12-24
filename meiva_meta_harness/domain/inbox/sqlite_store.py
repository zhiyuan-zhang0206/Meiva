from __future__ import annotations

import json
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryReceipt,
    DeliveryResult,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from meiva_meta_harness.domain.inbox.quiet_notice import is_quiet_notice
from meiva_meta_harness.domain.timeline.mapping import inbox_item_write
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4


def read_receipt(
    conn: Connection, agent: UUID, principal: OriginPrincipal, operation_key: OperationKey
) -> DeliveryReceipt | None:
    query = conn.execute(
        "SELECT id, digest FROM host_inbox WHERE principal = ? AND operation_key = ?",
        (principal.value, operation_key.value),
    )
    match object_of(query.fetchone):
        case None:
            return None
        case (int() as inbox_id, str() as digest):
            return DeliveryReceipt(agent, principal, operation_key, digest, inbox_id)
        case _:
            raise ValueError("malformed committed inbox row")


def read_inbound_replay(conn: Connection, request: InboundRequest) -> DeliveryResult | None:
    receipt = read_receipt(conn, request.agent, request.principal, request.operation_key)
    if receipt is None:
        return None
    if receipt.digest != request_digest(request):
        raise OperationKeyConflictError("peer request receipt has different content")
    return DeliveryResult(receipt, inserted=False)


def newest_inbox_id(conn: Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM host_inbox")
    match object_of(row.fetchone):
        case (int() as inbox_id,):
            return inbox_id
        case _:
            raise ValueError("Invalid inbox high-water mark")


def insert_inbound(
    conn: Connection, request: InboundRequest, *, digest: str, sender_alias: int | None = None
) -> DeliveryReceipt:
    operation_id = inbox_operation_id(request.agent, request.principal, request.operation_key)
    query = conn.execute(
        """
        INSERT INTO host_inbox
            (inbox_operation_id, principal, operation_key, digest, kind, content, payload_json,
             delivery, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
        RETURNING id, received_at
        """,
        (
            operation_id,
            request.principal.value,
            request.operation_key.value,
            digest,
            request.kind.value,
            request.content,
            request.payload_json,
            request.delivery.value,
        ),
    )
    match object_of(query.fetchone):
        case (int() as inbox_id, str() as received_at):
            pass
        case _:
            raise RuntimeError("host inbox insert did not return its row")
    quiet = is_quiet_notice(request.kind, request.payload_json)
    _ = TimelineStoreV4().append_item(
        conn,
        inbox_item_write(
            inbox_id=inbox_id,
            principal=request.principal.value,
            operation_key=request.operation_key.value,
            kind=request.kind,
            content=request.content,
            payload_json=request.payload_json,
            delivery=request.delivery,
            received_at=received_at,
            status=TimelineItemStatus.COMPLETED if quiet else TimelineItemStatus.PENDING,
            sender_alias=sender_alias,
        ),
    )
    return DeliveryReceipt(
        request.agent, request.principal, request.operation_key, digest, inbox_id
    )


def read_inbound_received_times(conn: Connection, inbox_ids: tuple[int, ...]) -> dict[int, str]:
    rows = conn.execute(
        "SELECT id, received_at FROM host_inbox "
        "WHERE received_at IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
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
    kind: InboxKind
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
    )


def read_inbound_fact(conn: Connection, agent: UUID, inbox_id: int) -> HostInboundFact | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    rows = _read_inbound_facts(conn, agent, after_id=inbox_id - 1, through_id=inbox_id, limit=1)
    return rows[0] if rows else None


_INBOX_FACT_QUERY = """
SELECT id, principal, operation_key, digest, kind, content, payload_json, delivery
FROM host_inbox WHERE id > ? AND id <= ? ORDER BY id {order} LIMIT ?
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
) -> list[HostInboundFact]:
    if not conn.in_transaction:
        raise RuntimeError("inbox facts must share the owner snapshot transaction")
    query = _INBOX_FACT_DESC if descending else _INBOX_FACT_ASC
    rows = conn.execute(query, (after_id, through_id, limit))
    return [_inbound_fact(agent, row) for row in object_sequence(rows.fetchall())]


def _inbound_fact(agent: UUID, row: object) -> HostInboundFact:
    match row:
        case (
            int() as inbox_id,
            str() as principal,
            str() as key,
            str() as digest,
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
            return HostInboundFact(
                receipt, InboxKind(kind), content, payload, InboxDelivery(delivery)
            )
        case _:
            raise ValueError("malformed committed inbox row")
