from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event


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
                )
            case _:
                raise TypeError("expected external_event_subscriptions row tuple")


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
) -> ExternalSubscription:
    types_json = json.dumps(list(event_types), separators=(",", ":"))
    _ = conn.execute(
        """
        INSERT OR REPLACE INTO external_event_subscriptions (
            id, agent_uuid, event_types_json, delivery_mode, webhook_url, hmac_secret, created_at, last_cursor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (subscription_id, agent_uuid, types_json, delivery_mode, webhook_url, hmac_secret, now),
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
    )


def list_subscriptions(
    conn: sqlite3.Connection, *, agent_uuid: str | None = None
) -> tuple[ExternalSubscription, ...]:
    if agent_uuid is None:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, event_types_json, delivery_mode,
                       webhook_url, hmac_secret, created_at, last_cursor
                FROM external_event_subscriptions ORDER BY created_at ASC
                """
            ).fetchall()
        )
    else:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, event_types_json, delivery_mode,
                       webhook_url, hmac_secret, created_at, last_cursor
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
