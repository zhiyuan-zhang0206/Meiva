from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from base.api_contracts.host.self_capability import (
    INBOX_MESSAGE_EVENT_NAMES,
    INBOX_MESSAGE_EVENT_TYPE,
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
)
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .migrate import host_db_connection

ALLOWED_SUBSCRIPTION_EVENTS: Final[frozenset[str]] = INBOX_MESSAGE_EVENT_NAMES


def _decode_str_tuple(raw: str) -> tuple[str, ...]:
    parsed = object_of(json.loads, raw)
    if not is_object_list(parsed):
        raise TypeError("expected JSON array of strings")
    items: list[str] = []
    for item in parsed:
        if not isinstance(item, str):
            raise TypeError(f"expected string item, got {type(item).__name__}")
        items.append(item)
    return tuple(items)


@dataclass(frozen=True, slots=True)
class McpSubscription:
    id: str
    agent_uuid: str
    client_id: str
    event_types: tuple[str, ...]
    delivery_mode: str
    webhook_url: str | None
    hmac_secret: str | None
    created_at: str
    last_cursor: int
    expires_at: str | None = None
    prev_hmac_secret: str | None = None
    prev_secret_until: str | None = None

    @classmethod
    def from_row(cls, raw_row: object) -> McpSubscription:
        match raw_row:
            case (
                str() as sub_id,
                str() as agent_uuid,
                str() as client_id,
                str() as types_json,
                str() as mode,
                str() | None as webhook_url,
                str() | None as hmac_secret,
                str() as created_at,
                int() as last_cursor,
                str() | None as expires_at,
                str() | None as prev_hmac_secret,
                str() | None as prev_secret_until,
            ) if not isinstance(last_cursor, bool):
                return cls(
                    id=sub_id,
                    agent_uuid=agent_uuid,
                    client_id=client_id,
                    event_types=_decode_str_tuple(types_json),
                    delivery_mode=mode,
                    webhook_url=webhook_url,
                    hmac_secret=hmac_secret,
                    created_at=created_at,
                    last_cursor=last_cursor,
                    expires_at=expires_at,
                    prev_hmac_secret=prev_hmac_secret,
                    prev_secret_until=prev_secret_until,
                )
            case _:
                raise TypeError("expected mcp_event_subscriptions row tuple")


def _resolve_secret_rotation(
    conn: sqlite3.Connection,
    subscription_id: str,
    new_secret: str | None,
    *,
    now: str,
    prev_secret_until: str | None,
) -> tuple[str | None, str | None]:
    existing = object_of(
        conn.execute(
            """
            SELECT hmac_secret, prev_hmac_secret, prev_secret_until
            FROM mcp_event_subscriptions
            WHERE id = ?
            """,
            (subscription_id,),
        ).fetchone
    )
    match existing:
        case None:
            return None, None
        case (
            str() | None as old_secret,
            str() | None as old_prev,
            str() | None as old_prev_until,
        ):
            if (
                old_secret is not None
                and old_secret != new_secret
                and prev_secret_until is not None
            ):
                return old_secret, prev_secret_until
            if (
                old_secret == new_secret
                and old_prev is not None
                and old_prev_until is not None
                and old_prev_until > now
            ):
                return old_prev, old_prev_until
            return None, None
        case _:
            raise TypeError("expected existing subscription secret columns")


def create_subscription(
    conn: sqlite3.Connection,
    *,
    subscription_id: str,
    client_id: str,
    agent_uuid: str,
    event_types: tuple[str, ...],
    delivery_mode: str,
    webhook_url: str | None,
    hmac_secret: str | None,
    now: str,
    expires_at: str | None = None,
    prev_secret_until: str | None = None,
) -> McpSubscription:
    if not event_types or any(ev not in ALLOWED_SUBSCRIPTION_EVENTS for ev in event_types):
        raise ValueError(
            "External subscriptions only support "
            f"{INBOX_MESSAGE_EVENT_TYPE} / {INBOX_MESSAGE_RECEIVED_EVENT_NAME} events"
        )
    types_json = json.dumps(list(event_types), separators=(",", ":"))
    prev_hmac_secret, effective_prev_until = _resolve_secret_rotation(
        conn,
        subscription_id,
        hmac_secret,
        now=now,
        prev_secret_until=prev_secret_until,
    )
    cursor = conn.execute(
        """
        INSERT OR REPLACE INTO mcp_event_subscriptions (
            id, agent_uuid, client_id, event_types_json, delivery_mode, webhook_url, hmac_secret,
            created_at, last_cursor, expires_at, prev_hmac_secret, prev_secret_until
        ) SELECT ?, ?, client_id, ?, ?, ?, ?, ?, 0, ?, ?, ? FROM mcp_oauth_clients
        WHERE client_id = ? AND agent_uuid = ? AND wakeability = 'wakeable'
        """,
        (
            subscription_id,
            agent_uuid,
            types_json,
            delivery_mode,
            webhook_url,
            hmac_secret,
            now,
            expires_at,
            prev_hmac_secret,
            effective_prev_until,
            client_id,
            agent_uuid,
        ),
    )
    if cursor.rowcount != 1:
        raise ValueError("Webhook subscriptions require a wakeable OAuth client for this Agent")
    return McpSubscription(
        id=subscription_id,
        client_id=client_id,
        agent_uuid=agent_uuid,
        event_types=event_types,
        delivery_mode=delivery_mode,
        webhook_url=webhook_url,
        hmac_secret=hmac_secret,
        created_at=now,
        last_cursor=0,
        expires_at=expires_at,
        prev_hmac_secret=prev_hmac_secret,
        prev_secret_until=effective_prev_until,
    )


def list_subscriptions(
    conn: sqlite3.Connection, *, agent_uuid: str | None = None
) -> tuple[McpSubscription, ...]:
    rows = object_sequence(
        conn.execute(
            """
            SELECT s.id, s.agent_uuid, s.client_id, s.event_types_json, s.delivery_mode,
                   s.webhook_url, s.hmac_secret, s.created_at, s.last_cursor,
                   s.expires_at, s.prev_hmac_secret, s.prev_secret_until
            FROM mcp_event_subscriptions AS s
            JOIN mcp_oauth_clients AS c
              ON c.client_id = s.client_id AND c.agent_uuid = s.agent_uuid
            WHERE c.wakeability = 'wakeable' AND (? IS NULL OR s.agent_uuid = ?)
            ORDER BY s.created_at ASC
            """,
            (agent_uuid, agent_uuid),
        ).fetchall()
    )
    return tuple(McpSubscription.from_row(row) for row in rows)


def delete_subscription(conn: sqlite3.Connection, subscription_id: str) -> bool:
    cursor = conn.execute(
        "DELETE FROM mcp_event_subscriptions WHERE id = ?",
        (subscription_id,),
    )
    return cursor.rowcount > 0


def record_agent_contact(conn: sqlite3.Connection, agent_uuid: str, contacted_at: str) -> None:
    _ = conn.execute(
        """
        INSERT INTO mcp_agent_contacts (agent_uuid, last_contact_at) VALUES (?, ?)
        ON CONFLICT (agent_uuid) DO UPDATE SET last_contact_at = excluded.last_contact_at
        """,
        (agent_uuid, contacted_at),
    )


def read_last_contact(host_db: Path, agent: UUID) -> datetime | None:
    """When a Cloud Personal Agent last acted as itself on this Host; None for any other Agent."""
    with host_db_connection(host_db, read_only=True) as conn:
        found = object_of(
            conn.execute(
                "SELECT last_contact_at FROM mcp_agent_contacts WHERE agent_uuid = ?",
                (str(agent),),
            ).fetchone
        )
    match found:
        case None:
            return None
        case (str() as contacted_at,):
            return datetime.fromisoformat(contacted_at)
        case _:
            raise ValueError("an Agent contact row is malformed")


def record_inbox_observations(
    conn: sqlite3.Connection,
    client_id: str,
    agent_uuid: str,
    inbox_ids: Sequence[int],
    *,
    webhook_delivered_at: str | None = None,
    pulled_at: str | None = None,
) -> None:
    _ = conn.executemany(
        """
        INSERT INTO mcp_inbox_observations (
            client_id, agent_uuid, inbox_id, webhook_delivered_at, pulled_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (client_id, agent_uuid, inbox_id) DO UPDATE SET
            webhook_delivered_at = coalesce(
                mcp_inbox_observations.webhook_delivered_at, excluded.webhook_delivered_at
            ),
            pulled_at = coalesce(mcp_inbox_observations.pulled_at, excluded.pulled_at)
        """,
        (
            (client_id, agent_uuid, inbox_id, webhook_delivered_at, pulled_at)
            for inbox_id in inbox_ids
        ),
    )
