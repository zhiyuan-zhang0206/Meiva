from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import TypeAdapter

from base.api_contracts.user_delivery import StepItem
from base.host.boundary.untyped import object_of


@dataclass(frozen=True, slots=True)
class AppliedExternalInbox:
    inbox_id: int
    agent_uuid: str
    from_principal: str
    from_alias: int | None
    content: str
    operation_key: str
    created_at: str
    quote_json: str | None = None


def _req_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise TypeError(f"expected string for {key!r}")
    return value


def _opt_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected string or None for {key!r}")
    return value


def _req_int(mapping: Mapping[str, object], key: str) -> int:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int for {key!r}")
    return value


def _opt_int(mapping: Mapping[str, object], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int or None for {key!r}")
    return value


def _int_default(mapping: Mapping[str, object], key: str, default: int = 0) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, int):
        raise TypeError(f"expected int for {key!r}")
    return value


def _json_str_field(mapping: Mapping[str, object], key: str, default: str = "{}") -> str:
    value = mapping.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _apply_external_agent(
    conn: sqlite3.Connection, *, peer_host: str, payload: Mapping[str, object], updated_at: str
) -> None:
    agent_uuid = _req_str(payload, "uuid")
    client_name = _req_str(payload, "client_name")
    conflict = object_of(
        conn.execute(
            "SELECT uuid FROM external_agents WHERE client_name = ? AND uuid != ?",
            (client_name, agent_uuid),
        ).fetchone
    )
    if conflict is not None:
        existing_uuid: str | None = None
        match conflict:
            case (str() as owner_uuid,):
                existing_uuid = owner_uuid
            case _:
                pass
        logging.getLogger(__name__).warning(
            "Skipping synced external_agent %s from %s: client_name %r already owned by %s",
            agent_uuid,
            peer_host,
            client_name,
            existing_uuid,
        )
        return
    last_seen = _opt_str(payload, "last_seen_at") or updated_at
    created_at = _opt_str(payload, "created_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO external_agents (
            alias, uuid, client_name, label, harness, connected_host, status, last_seen_at, created_at, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(uuid) DO UPDATE SET
            alias = excluded.alias,
            label = excluded.label,
            harness = excluded.harness,
            connected_host = excluded.connected_host,
            status = excluded.status,
            last_seen_at = excluded.last_seen_at,
            metadata_json = excluded.metadata_json
        WHERE excluded.last_seen_at >= external_agents.last_seen_at
        """,
        (
            _req_int(payload, "alias"),
            agent_uuid,
            client_name,
            _req_str(payload, "label"),
            _req_str(payload, "harness"),
            _opt_str(payload, "connected_host") or peer_host,
            _opt_str(payload, "status") or "online",
            last_seen,
            created_at,
            _json_str_field(payload, "metadata_json", "{}"),
        ),
    )


def _apply_external_inbox(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> AppliedExternalInbox | None:
    agent_uuid = _req_str(payload, "agent_uuid")
    from_principal = _req_str(payload, "from_principal")
    from_alias = _opt_int(payload, "from_alias")
    content = _req_str(payload, "content")
    operation_key = _req_str(payload, "operation_key")
    created_at = _opt_str(payload, "created_at") or updated_at
    acked_at = _opt_str(payload, "acked_at")
    quote_json = _opt_str(payload, "quote_json")
    existing = object_of(
        conn.execute(
            "SELECT id FROM external_agent_inbox WHERE agent_uuid = ? AND operation_key = ?",
            (agent_uuid, operation_key),
        ).fetchone
    )
    cursor = conn.execute(
        """
        INSERT INTO external_agent_inbox (
            agent_uuid, from_principal, from_alias, content, operation_key, created_at, acked_at,
            quote_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_uuid, operation_key) DO UPDATE SET
            acked_at = COALESCE(excluded.acked_at, external_agent_inbox.acked_at),
            quote_json = COALESCE(external_agent_inbox.quote_json, excluded.quote_json)
        """,
        (
            agent_uuid,
            from_principal,
            from_alias,
            content,
            operation_key,
            created_at,
            acked_at,
            quote_json,
        ),
    )
    if existing is not None or acked_at is not None:
        return None
    raw_id = cursor.lastrowid
    if raw_id is None:
        row = object_of(
            conn.execute(
                "SELECT id FROM external_agent_inbox WHERE agent_uuid = ? AND operation_key = ?",
                (agent_uuid, operation_key),
            ).fetchone
        )
        if not isinstance(row, tuple) or not row or not isinstance(row[0], int):
            raise RuntimeError("Failed to resolve inserted external_agent_inbox id")
        raw_id = row[0]
    return AppliedExternalInbox(
        inbox_id=int(raw_id),
        agent_uuid=agent_uuid,
        from_principal=from_principal,
        from_alias=from_alias,
        content=content,
        operation_key=operation_key,
        created_at=created_at,
        quote_json=quote_json,
    )


def _apply_external_reply(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    _ = conn.execute(
        """
        INSERT INTO external_agent_replies (
            agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(reply_key) DO UPDATE SET
            read_at = COALESCE(excluded.read_at, external_agent_replies.read_at)
        """,
        (
            _req_str(payload, "agent_uuid"),
            _opt_int(payload, "inbox_id"),
            _req_str(payload, "content"),
            _req_str(payload, "reply_key"),
            _opt_str(payload, "created_at") or updated_at,
            _json_str_field(payload, "suggestions_json", "[]"),
            _opt_str(payload, "read_at"),
        ),
    )


def _apply_external_subscription(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    if _int_default(payload, "deleted", 0):
        _ = conn.execute(
            "DELETE FROM external_event_subscriptions WHERE id = ?",
            (_req_str(payload, "id"),),
        )
        return
    _ = conn.execute(
        """
        INSERT INTO external_event_subscriptions (
            id, agent_uuid, event_types_json, delivery_mode, webhook_url, hmac_secret,
            created_at, last_cursor, expires_at, prev_hmac_secret, prev_secret_until
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            event_types_json = excluded.event_types_json,
            delivery_mode = excluded.delivery_mode,
            webhook_url = excluded.webhook_url,
            hmac_secret = excluded.hmac_secret,
            last_cursor = MAX(external_event_subscriptions.last_cursor, excluded.last_cursor),
            expires_at = excluded.expires_at,
            prev_hmac_secret = excluded.prev_hmac_secret,
            prev_secret_until = excluded.prev_secret_until
        """,
        (
            _req_str(payload, "id"),
            _req_str(payload, "agent_uuid"),
            _json_str_field(payload, "event_types_json", "[]"),
            _req_str(payload, "delivery_mode"),
            _opt_str(payload, "webhook_url"),
            _opt_str(payload, "hmac_secret"),
            _opt_str(payload, "created_at") or updated_at,
            _int_default(payload, "last_cursor", 0),
            _opt_str(payload, "expires_at"),
            _opt_str(payload, "prev_hmac_secret"),
            _opt_str(payload, "prev_secret_until"),
        ),
    )


def _apply_external_work_step(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    _ = conn.execute(
        """
        INSERT INTO external_agent_work_steps (
            agent_uuid, turn_key, inbox_id, display_id, item_id, kind, payload,
            source, created_at, started_at, ended_at, activity_pending, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_uuid, turn_key, item_id) DO UPDATE SET
            inbox_id = COALESCE(excluded.inbox_id, external_agent_work_steps.inbox_id),
            display_id = COALESCE(excluded.display_id, external_agent_work_steps.display_id),
            kind = excluded.kind,
            payload = excluded.payload,
            source = COALESCE(excluded.source, external_agent_work_steps.source),
            created_at = COALESCE(external_agent_work_steps.created_at, excluded.created_at),
            started_at = COALESCE(external_agent_work_steps.started_at, excluded.started_at),
            ended_at = COALESCE(excluded.ended_at, external_agent_work_steps.ended_at),
            activity_pending = excluded.activity_pending,
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= external_agent_work_steps.updated_at
        """,
        (
            _req_str(payload, "agent_uuid"),
            _req_str(payload, "turn_key"),
            _opt_int(payload, "inbox_id"),
            _opt_int(payload, "display_id"),
            _req_str(payload, "item_id"),
            _req_str(payload, "kind"),
            _req_str(payload, "payload"),
            _opt_str(payload, "source"),
            _opt_str(payload, "created_at"),
            _opt_str(payload, "started_at"),
            _opt_str(payload, "ended_at"),
            _opt_int(payload, "activity_pending"),
            _opt_str(payload, "updated_at") or updated_at,
        ),
    )


def _apply_external_chat_view(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    agent_uuid = _req_str(payload, "agent_uuid")
    hidden = 1 if _int_default(payload, "hidden", 0) else 0
    seen_id = max(0, _int_default(payload, "seen_id", 0))
    manual_rev = _opt_int(payload, "manual_unread_revision")
    next_rev = max(1, _int_default(payload, "next_revision", 1))
    row_updated = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO external_chat_view (
            agent_uuid, hidden, seen_id, manual_unread_revision, next_revision, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_uuid) DO UPDATE SET
            hidden = excluded.hidden,
            seen_id = MAX(external_chat_view.seen_id, excluded.seen_id),
            manual_unread_revision = excluded.manual_unread_revision,
            next_revision = MAX(external_chat_view.next_revision, excluded.next_revision),
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= external_chat_view.updated_at
        """,
        (agent_uuid, hidden, seen_id, manual_rev, next_rev, row_updated),
    )


_STEP_LIST_ADAPTER: TypeAdapter[list[StepItem]] = TypeAdapter(list[StepItem])


def _apply_external_steps(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    agent_uuid = _req_str(payload, "agent_uuid")
    steps_json = _json_str_field(payload, "steps_json", "[]")
    _ = _STEP_LIST_ADAPTER.validate_json(steps_json)
    row_updated = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO external_agent_steps (agent_uuid, steps_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(agent_uuid) DO UPDATE SET
            steps_json = excluded.steps_json,
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= external_agent_steps.updated_at
        """,
        (agent_uuid, steps_json, row_updated),
    )


def apply_external_sync_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
    applied_inbox: list[AppliedExternalInbox] | None = None,
) -> bool:
    if kind == "external_agent":
        _apply_external_agent(conn, peer_host=peer_host, payload=payload, updated_at=updated_at)
        return True
    if kind == "external_inbox":
        inserted = _apply_external_inbox(conn, payload=payload, updated_at=updated_at)
        if inserted is not None and applied_inbox is not None:
            applied_inbox.append(inserted)
        return True
    if kind == "external_reply":
        _apply_external_reply(conn, payload=payload, updated_at=updated_at)
        return True
    if kind == "external_chat_view":
        _apply_external_chat_view(conn, payload=payload, updated_at=updated_at)
        return True
    if kind == "external_subscription":
        _apply_external_subscription(conn, payload=payload, updated_at=updated_at)
        return True
    if kind == "external_work_step":
        _apply_external_work_step(conn, payload=payload, updated_at=updated_at)
        return True
    if kind == "external_steps":
        _apply_external_steps(conn, payload=payload, updated_at=updated_at)
        return True
    return False
