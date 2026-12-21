"""The ordered, durable Inbox view for a paired Bridge."""

from sqlite3 import Connection, IntegrityError

from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.quote import host_chat_quote, quoted_context
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.external_bridge.wire import (
    BridgeAck,
    BridgeAckResult,
    BridgeAttachmentRead,
    BridgeAttachmentWindow,
    BridgeInboxItem,
    BridgePage,
    BridgePull,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import (
    SenderLookup,
    inbound_content,
    inbound_peer_for,
    inbound_source,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentRequest,
    inbound_attachments,
    read_attachment_with_digest,
)

from .events import read_projected_status

_TIMELINE_STORE = TimelineStoreV4()


def inbox_watermark(conn: Connection) -> int:
    return _read_maximum(conn, "SELECT COALESCE(MAX(id), 0) FROM host_inbox")


def _read_maximum(conn: Connection, query: str, args: tuple[str, ...] = ()) -> int:
    match object_of(conn.execute(query, args).fetchone):
        case (int() as value,):
            return value
        case _:
            raise ValueError("Malformed Bridge inbox watermark")


def _upper_bound(conn: Connection, body: BridgePull) -> int:
    if read_projected_status(conn, body.binding_id, body.generation) == "idle":
        return MAX_SEQ
    return _read_maximum(
        conn,
        "SELECT COALESCE(MAX(id), 0) FROM host_inbox WHERE delivery = ?",
        (InboxDelivery.STEER.value,),
    )


def _pending_ids(conn: Connection, body: BridgePull) -> list[int]:
    rows = conn.execute(
        """
        SELECT i.id FROM host_inbox AS i
        WHERE i.id > ? AND i.id <= ? AND NOT EXISTS (
            SELECT 1 FROM host_client_inbox_ack WHERE inbox_id = i.id
        )
        ORDER BY i.id LIMIT ?
        """,
        (body.cursor, _upper_bound(conn, body), body.limit + 1),
    )
    ids: list[int] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (int() as inbox_id,):
                ids.append(inbox_id)
            case _:
                raise ValueError("Malformed Bridge inbox ID")
    return ids


def _render_input(fact: HostInboundFact, lookup: SenderLookup | None) -> str:
    source = inbound_source(fact)
    return wrap_inbound(
        quoted_context(inbound_content(fact), host_chat_quote(fact.payload_json)),
        source,
        inputs=TimestampPolicy.off(),
        peer=inbound_peer_for(source, lookup, fact),
    )


def _read_offer(conn: Connection, key: tuple[str, int, int]) -> str | None:
    row = object_of(
        conn.execute(
            "SELECT content FROM host_bridge_inbox_offer "
            "WHERE binding_id = ? AND generation = ? AND inbox_id = ?",
            key,
        ).fetchone
    )
    match row:
        case None:
            return None
        case (str() as content,):
            return content
        case _:
            raise ValueError("Malformed Bridge inbox offer")


def _offer(
    conn: Connection, body: BridgePull, inbox_id: int, lookup: SenderLookup | None
) -> BridgeInboxItem:
    fact = read_inbound_fact(conn, body.agent_uuid, inbox_id)
    if fact is None:
        raise ValueError("Bridge inbox item is missing")
    key = (body.binding_id, body.generation, inbox_id)
    content = _read_offer(conn, key)
    if content is None:
        content = _render_input(fact, lookup)
        _ = conn.execute(
            """
            INSERT INTO host_bridge_inbox_offer (binding_id, generation, inbox_id, content)
            VALUES (?, ?, ?, ?)
            """,
            (*key, content),
        )
    return BridgeInboxItem(
        inbox_id=inbox_id,
        operation_id=fact.receipt.inbox_operation_id,
        content=content,
        delivery_mode=fact.delivery,
        attachments=tuple(inbound_attachments(fact.payload_json)),
    )


def read_inbox_attachment(conn: Connection, body: BridgeAttachmentRead) -> BridgeAttachmentWindow:
    fact = read_inbound_fact(conn, body.agent_uuid, body.inbox_id)
    if fact is None:
        raise BridgeRequestError(404, "attachment_not_found", "Bridge attachment is unavailable")
    allowed = {info.id for info in inbound_attachments(fact.payload_json)}
    if body.attachment_id not in allowed:
        raise BridgeRequestError(
            403, "attachment_forbidden", "Attachment does not belong to this inbox item"
        )
    try:
        window, digest = read_attachment_with_digest(
            conn,
            AttachmentRequest(
                agent=body.agent_uuid,
                id=body.attachment_id,
                mode="read",
                offset=body.offset,
            ),
        )
    except LookupError as error:
        raise BridgeRequestError(
            404, "attachment_not_found", "Bridge attachment is unavailable"
        ) from error
    except ValueError as error:
        raise BridgeRequestError(400, "bad_request", str(error)) from error
    return BridgeAttachmentWindow(
        id=window.id,
        name=window.name,
        size=window.size,
        content_type=window.content_type,
        data=window.data,
        next_offset=window.next_offset,
        sha256=digest,
    )


def read_inbox_page(conn: Connection, body: BridgePull, lookup: SenderLookup | None) -> BridgePage:
    if body.cursor:
        watermark = inbox_watermark(conn)
        if body.cursor > watermark:
            raise BridgeRequestError(
                409,
                "cursor_gap",
                "Inbox cursor is ahead of the Host; restart the sweep",
                watermark=watermark,
            )
    ids = _pending_ids(conn, body)
    items = [_offer(conn, body, inbox_id, lookup) for inbox_id in ids[: body.limit]]
    return BridgePage(
        items=items, next_cursor=items[-1].inbox_id if len(ids) > body.limit else None
    )


def _existing_ack(conn: Connection, inbox_id: int) -> object:
    return object_of(
        conn.execute(
            """
            SELECT binding_id, generation, operation_id, provider, native_key
            FROM host_client_inbox_ack LEFT JOIN host_client_admission USING (inbox_id)
            WHERE inbox_id = ?
            """,
            (inbox_id,),
        ).fetchone
    )


def acknowledge(conn: Connection, body: BridgeAck) -> BridgeAckResult:
    fact = read_inbound_fact(conn, body.agent_uuid, body.inbox_id)
    offered = _read_offer(conn, (body.binding_id, body.generation, body.inbox_id))
    if (
        fact is None
        or fact.receipt.inbox_operation_id != body.operation_id
        or offered != body.content
        or body.receipt.provider != body.provider
    ):
        raise BridgeRequestError(409, "ack_conflict", "Bridge ACK does not match the inbox offer")
    expected = (
        body.binding_id,
        body.generation,
        body.operation_id,
        body.receipt.provider,
        body.receipt.native_key,
    )
    prior = _existing_ack(conn, body.inbox_id)
    if prior is not None:
        if prior != expected:
            raise BridgeRequestError(
                409, "ack_conflict", "Bridge ACK differs from the stored receipt"
            )
        return BridgeAckResult(already_acked=True)
    try:
        _ = conn.execute(
            """
            INSERT INTO host_client_inbox_ack (inbox_id, binding_id, generation, operation_id)
            VALUES (?, ?, ?, ?)
            """,
            (body.inbox_id, body.binding_id, body.generation, body.operation_id),
        )
        _ = conn.execute(
            "INSERT INTO host_client_admission (inbox_id, provider, native_key) VALUES (?, ?, ?)",
            (body.inbox_id, body.receipt.provider, body.receipt.native_key),
        )
    except IntegrityError as error:
        raise BridgeRequestError(
            409, "ack_conflict", "Bridge admission receipt is already in use"
        ) from error
    existing = _TIMELINE_STORE.get_item_by_inbox_id(conn, body.inbox_id)
    if existing is not None and existing.status is TimelineItemStatus.PENDING:
        _ = _TIMELINE_STORE.upsert_item(
            conn,
            TimelineItemWrite(
                item_id=existing.item_id,
                turn_id=existing.turn_id,
                parent_item_id=existing.parent_item_id,
                kind=existing.kind,
                status=TimelineItemStatus.COMPLETED,
                note_type=existing.note_type,
                note_harness=existing.note_harness,
                source=existing.source,
                show_timestamp=existing.show_timestamp,
                payload=existing.payload,
                body_state=existing.body_state,
                created_at=existing.created_at,
                started_at=existing.started_at,
                ended_at=existing.ended_at,
                inbox_id=existing.inbox_id,
                meta=existing.meta,
            ),
        )
    return BridgeAckResult(already_acked=False)
