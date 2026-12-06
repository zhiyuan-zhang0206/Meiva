"""Moved out of the parent module to keep it inside the file-size ceiling."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from fastapi import HTTPException
from psycopg import sql
from psycopg.errors import UniqueViolation
from psycopg_pool import ConnectionPool

from base import telemetry
from base.agents.inbox.insert import insert_inbound_message_in_transaction
from base.agents.inbox.wake import publish_inbound_wake
from base.agents.messages.inbound import PASSIVE_INBOUND_KEY, InboundKind, business_inbound_payload
from base.agents.messages.inbound_provenance import InboundProvenance
from base.api_contracts.caller_identity import caller_payload
from base.db import Database
from base.db.rows import query_one
from base.db.transaction import write_transaction
from base.events.live.bus import EventBus


def system_note_blocking(
    db: Database,
    bus: EventBus,
    pool: ConnectionPool,
    agent_id: int,
    content: str,
    source: str,
    note_tag: str,
    provenance: InboundProvenance | None = None,
    *,
    client_message_id: str,
    wake: bool = True,
) -> int:
    """Sync system-note INSERT — via to_thread (pool work off the event loop)."""
    payload: dict[str, object] = {
        "note_tag": note_tag,
    }
    # Freeze the delivery policy with the inbound receipt.
    payload["delivery_resurrect"] = wake
    if not wake:
        payload[PASSIVE_INBOUND_KEY] = True
    prepared_event = None
    with write_transaction(pool) as conn:
        inbound_id = _existing_receipt(conn, client_message_id, agent_id, content, source, payload)
        if inbound_id is None:
            try:
                with conn.transaction(), conn.cursor() as cur:
                    inbound_id, prepared_event = insert_inbound_message_in_transaction(
                        cur,
                        agent_id,
                        content,
                        source,
                        kind=InboundKind.SYSTEM_NOTE.value,
                        payload=payload,
                        provenance=provenance,
                    )
                    cur.execute(
                        "UPDATE inbound_messages SET client_message_id = %s WHERE id = %s",
                        (client_message_id, inbound_id),
                    )
            except UniqueViolation as exc:
                raise HTTPException(
                    status_code=409, detail="idempotency key already identifies another inbound"
                ) from exc

    if prepared_event is not None:
        telemetry.emit_prepared(prepared_event)
    if wake:
        publish_inbound_wake(db, bus, agent_id, str(inbound_id))
    return inbound_id


# meiva:note
# The inbound a client message id already identifies; `payload` is the stored jsonb.
@dataclass(frozen=True)
class _StoredNote:
    id: int
    agent_id: int
    content: str
    kind: str
    source: str
    payload: object


def _existing_receipt(
    conn: psycopg.Connection,
    key: str,
    agent_id: int,
    content: str,
    source: str,
    payload: dict[str, object],
) -> int | None:
    """Serialize same-key inserts and return the existing receipt on replay."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
    previous = query_one(
        conn,
        _StoredNote,
        sql.SQL(
            "SELECT id, agent_id, content, kind, source, {payload} AS payload "
            "FROM inbound_messages WHERE client_message_id = %s"
        ).format(payload=sql.SQL(business_inbound_payload(receipt=True))),
        (key,),
    )
    if previous is None:
        return None
    expected = caller_payload(source, payload)
    legacy = {key: value for key, value in (expected or {}).items() if key != PASSIVE_INBOUND_KEY}
    if (
        previous.agent_id,
        previous.content,
        previous.kind,
        previous.source,
    ) != (
        agent_id,
        content,
        InboundKind.SYSTEM_NOTE.value,
        source,
    ) or previous.payload not in (expected, legacy):
        raise HTTPException(
            status_code=409, detail="idempotency key identifies a different system note"
        )
    return previous.id
