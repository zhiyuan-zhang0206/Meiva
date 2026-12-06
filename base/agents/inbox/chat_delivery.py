"""Transactional identity for chat inbounds.

``client_message_id`` lives on the inbound row itself.  The unique claim,
immutable-identity check, and INSERT share one Postgres transaction, so a
gateway death between the commit and the response leaves no ambiguity: a retry
returns the original inbound id and never duplicates the message.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from base import telemetry
from base.agents.incarnation.visibility import promote_on_human_contact
from base.agents.messages.inbound import business_inbound_payload
from base.agents.messages.inbound_provenance import (
    InboundProvenance,
    content_sha256,
    is_human_message,
    source_assertion_match,
)
from base.api_contracts.caller_identity import caller_payload
from base.db import fetch_one
from base.db.rows import IdRow, query_one
from base.telemetry.audit_events import record_audit
from base.telemetry.tracing import current_carrier

_READ_CHAT_BY_KEY = sql.SQL(
    "SELECT id, agent_id, content, kind, source, {payload}, status "
    "FROM inbound_messages WHERE client_message_id = %s"
).format(payload=sql.SQL(business_inbound_payload(receipt=True)))


class ClientMessageConflictError(ValueError):
    """One client message id was reused for a different logical message."""


@dataclass(frozen=True, slots=True)
class ChatInboundReceipt:
    """The durable inbound identity and its recovery-relevant state."""

    inbound_id: int
    inserted: bool
    pending: bool
    visibility_promoted: bool = False


class ChatInboundCommittedError(RuntimeError):
    """Post-commit work failed; the attached receipt remains authoritative."""

    def __init__(
        self, receipt: ChatInboundReceipt, client_message_id: str | None, cause: Exception
    ) -> None:
        self.receipt = receipt
        self.client_message_id = client_message_id
        super().__init__(
            f"Chat inbound {receipt.inbound_id} committed; post-commit work failed: {cause}"
        )


def _matching_receipt(
    row: tuple[object, ...],
    *,
    client_message_id: str,
    agent_id: int,
    content: str,
    source: str,
    payload: dict[str, object] | None,
) -> ChatInboundReceipt:
    (
        inbound_id,
        stored_agent,
        stored_content,
        stored_kind,
        stored_source,
        stored_payload,
        stored_status,
    ) = row
    expected_payload = payload or None
    mismatches = [
        name
        for name, actual, expected in (
            ("agent_id", stored_agent, agent_id),
            ("content", stored_content, content),
            ("kind", stored_kind, "chat"),
            ("source", stored_source, source),
            ("payload", stored_payload, expected_payload),
        )
        if actual != expected
    ]
    if mismatches:
        raise ClientMessageConflictError(
            f"client message id {client_message_id!r} already identifies a different "
            f"message ({', '.join(mismatches)})"
        )
    if not isinstance(inbound_id, int):
        raise TypeError(f"chat inbound id must be int, got {type(inbound_id).__name__}")
    return ChatInboundReceipt(
        inbound_id=inbound_id,
        inserted=False,
        pending=stored_status == "pending",
    )


def claim_fresh_chat_key(db: psycopg.Connection, client_message_id: str) -> bool:
    _ = db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (client_message_id,))
    existing = query_one(
        db,
        IdRow,
        "SELECT id FROM inbound_messages WHERE client_message_id = %s",
        (client_message_id,),
    )
    return existing is None


def reconcile_chat_inbound(
    db: psycopg.Connection,
    *,
    client_message_id: str,
    agent_id: int,
    content: str,
    source: str,
    payload: dict[str, object] | None,
) -> ChatInboundReceipt | None:
    """Return the matching durable inbound, absent, or fail on key misuse."""
    payload = caller_payload(source, payload)
    with db.cursor() as cur:
        cur.execute(
            _READ_CHAT_BY_KEY,
            (client_message_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return _matching_receipt(
        row,
        client_message_id=client_message_id,
        agent_id=agent_id,
        content=content,
        source=source,
        payload=payload,
    )


# meiva:note
# Insert one logical chat, or return its existing same-key inbound id.
# `publish_wake(agent_id, payload)` is the best-effort wake for a newly inserted inbound
# (`base.agents.inbox.wake.publish_inbound_wake` bound to the caller's handles).
def insert_chat_inbound_once(
    db: psycopg.Connection,
    *,
    agent_id: int,
    content: str,
    source: str,
    payload: dict[str, object] | None,
    client_message_id: str | None,
    provenance: InboundProvenance | None = None,
    publish_wake: Callable[[int, str], bool],
    emit_event: Callable[[telemetry.Event], None] = telemetry.emit_prepared,
) -> ChatInboundReceipt:
    with db.transaction():
        receipt, prepared_event = insert_chat_inbound_in_transaction(
            db,
            agent_id=agent_id,
            content=content,
            source=source,
            payload=payload,
            client_message_id=client_message_id,
            provenance=provenance,
        )
    db.commit()
    try:
        if prepared_event is not None:
            emit_event(prepared_event)
        if receipt.inserted:
            publish_wake(agent_id, str(receipt.inbound_id))
    except Exception as exc:
        # Preserve the committed fact while propagating the original failure.
        raise ChatInboundCommittedError(receipt, client_message_id, exc) from exc
    return receipt


def insert_chat_inbound_in_transaction(
    db: psycopg.Connection,
    *,
    agent_id: int,
    content: str,
    source: str,
    payload: dict[str, object] | None,
    client_message_id: str | None,
    provenance: InboundProvenance | None = None,
) -> tuple[ChatInboundReceipt, telemetry.Event | None]:
    """Write the chat identity and audit facts in an active caller transaction.

    The caller owns commit or rollback and any post-commit emission/wake.
    No connection is opened, transaction committed or event dispatched here.
    Return the receipt and optional recorded event for post-commit emission.
    """
    if db.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("chat inbound writer requires an active caller-owned transaction")
    payload = caller_payload(source, payload)
    encoded_payload = json.dumps(payload) if payload else None
    source_verified_by = provenance.source_verified_by if provenance is not None else None
    source_transport = provenance.source_transport if provenance is not None else None
    content_hash = content_sha256(content) if provenance is not None else None
    assertion_match = source_assertion_match(source, provenance) if provenance is not None else None
    trace_context = current_carrier() if source.startswith("agent:") else {}
    inserted = query_one(
        db,
        IdRow,
        "INSERT INTO inbound_messages "
        "(agent_id, content, kind, source, payload, client_message_id, "
        "source_verified_by, source_transport, content_hash, source_assertion_match, trace_context) "
        "VALUES (%s, %s, 'chat', %s, %s::jsonb, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (client_message_id) WHERE client_message_id IS NOT NULL "
        "DO NOTHING RETURNING id",
        (
            agent_id,
            content,
            source,
            encoded_payload,
            client_message_id,
            source_verified_by,
            source_transport,
            content_hash,
            assertion_match,
            Jsonb(trace_context) if trace_context else None,
        ),
    )
    if inserted is None:
        if client_message_id is None:
            raise RuntimeError("a NULL client message id cannot conflict")
        with db.cursor() as cur:
            cur.execute(
                _READ_CHAT_BY_KEY,
                (client_message_id,),
            )
            receipt = _matching_receipt(
                fetch_one(cur, "select conflicting client message"),
                client_message_id=client_message_id,
                agent_id=agent_id,
                content=content,
                source=source,
                payload=payload,
            )
    else:
        promoted = is_human_message(source, provenance) and promote_on_human_contact(db, agent_id)
        receipt = ChatInboundReceipt(
            inbound_id=inserted.id, inserted=True, pending=True, visibility_promoted=promoted
        )

    prepared_event: telemetry.Event | None = None
    if receipt.inserted and source.startswith("agent:"):
        sender_id: int | None = None
        with contextlib.suppress(ValueError):
            sender_id = int(source.removeprefix("agent:"))
        prepared_event = telemetry.prepare_event(
            "audit",
            "send_message",
            agent_id=agent_id,
            source=source,
            target_agent_id=sender_id,
            attributes={"inbound_id": receipt.inbound_id, "content": content},
        )
        prepared_event = record_audit(db, prepared_event)

    return receipt, prepared_event
