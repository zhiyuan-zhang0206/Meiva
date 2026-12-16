from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Final

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event

ALLOWED_SUBSCRIPTION_EVENTS: Final[frozenset[str]] = frozenset(
    {"inbox_message", "inbox.message_received"}
)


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
class ExternalSubscription:
    id: str
    agent_uuid: str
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
    def from_row(cls, raw_row: object) -> ExternalSubscription:
        match raw_row:
            case (
                str() as sub_id,
                str() as agent_uuid,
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
                raise TypeError("expected external_event_subscriptions row tuple")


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
            FROM external_event_subscriptions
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
    agent_uuid: str,
    event_types: tuple[str, ...],
    delivery_mode: str,
    webhook_url: str | None,
    hmac_secret: str | None,
    now: str,
    expires_at: str | None = None,
    prev_secret_until: str | None = None,
) -> ExternalSubscription:
    if not event_types or any(ev not in ALLOWED_SUBSCRIPTION_EVENTS for ev in event_types):
        raise ValueError(
            "External subscriptions only support inbox_message / inbox.message_received events"
        )
    types_json = json.dumps(list(event_types), separators=(",", ":"))
    prev_hmac_secret, effective_prev_until = _resolve_secret_rotation(
        conn,
        subscription_id,
        hmac_secret,
        now=now,
        prev_secret_until=prev_secret_until,
    )
    _ = conn.execute(
        """
        INSERT OR REPLACE INTO external_event_subscriptions (
            id, agent_uuid, event_types_json, delivery_mode, webhook_url, hmac_secret,
            created_at, last_cursor, expires_at, prev_hmac_secret, prev_secret_until
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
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
        ),
    )
    _ = append_sync_event(
        conn,
        kind="external_subscription",
        entity_key=subscription_id,
        payload={
            "id": subscription_id,
            "agent_uuid": agent_uuid,
            "event_types_json": types_json,
            "delivery_mode": delivery_mode,
            "webhook_url": webhook_url,
            "hmac_secret": hmac_secret,
            "created_at": now,
            "last_cursor": 0,
            "expires_at": expires_at,
            "prev_hmac_secret": prev_hmac_secret,
            "prev_secret_until": effective_prev_until,
        },
        updated_at=now,
        compact_entity=True,
    )
    return ExternalSubscription(
        id=subscription_id,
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
) -> tuple[ExternalSubscription, ...]:
    if agent_uuid is None:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, event_types_json, delivery_mode,
                       webhook_url, hmac_secret, created_at, last_cursor,
                       expires_at, prev_hmac_secret, prev_secret_until
                FROM external_event_subscriptions ORDER BY created_at ASC
                """
            ).fetchall()
        )
    else:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, event_types_json, delivery_mode,
                       webhook_url, hmac_secret, created_at, last_cursor,
                       expires_at, prev_hmac_secret, prev_secret_until
                FROM external_event_subscriptions WHERE agent_uuid = ? ORDER BY created_at ASC
                """,
                (agent_uuid,),
            ).fetchall()
        )
    return tuple(ExternalSubscription.from_row(row) for row in rows)


def delete_subscription(conn: sqlite3.Connection, subscription_id: str, *, now: str) -> bool:
    cursor = conn.execute(
        "DELETE FROM external_event_subscriptions WHERE id = ?",
        (subscription_id,),
    )
    if cursor.rowcount <= 0:
        return False
    _ = append_sync_event(
        conn,
        kind="external_subscription",
        entity_key=subscription_id,
        payload={"id": subscription_id, "deleted": 1},
        updated_at=now,
        compact_entity=True,
    )
    return True


def advance_subscription_cursor(
    conn: sqlite3.Connection, subscription_id: str, cursor_val: int
) -> None:
    _ = conn.execute(
        """
        UPDATE external_event_subscriptions
        SET last_cursor = MAX(last_cursor, ?)
        WHERE id = ?
        """,
        (cursor_val, subscription_id),
    )
