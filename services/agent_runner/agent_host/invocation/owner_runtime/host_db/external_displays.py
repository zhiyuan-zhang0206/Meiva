from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeGuard

from base.api_contracts.user_delivery import PublishMessage
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _require_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer column, got {type(value).__name__}")
    return value


def _optional_int(value: object) -> int | None:
    return None if value is None else _require_int(value)


def _require_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string column, got {type(value).__name__}")
    return value


def _optional_str(value: object) -> str | None:
    return None if value is None else _require_str(value)


def _decode_str_tuple(raw: str) -> tuple[str, ...]:
    parsed = object_of(json.loads, raw)
    if not is_object_list(parsed):
        raise TypeError("expected JSON array of strings")
    return tuple(_require_str(item) for item in parsed)


@dataclass(frozen=True, slots=True)
class ExternalReplyItem:
    id: int
    agent_uuid: str
    inbox_id: int | None
    content: str
    reply_key: str
    created_at: str
    suggestions: tuple[str, ...] = ()
    read_at: str | None = None

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalReplyItem:
        if not _is_row_tuple(raw_row) or len(raw_row) < 6:
            raise TypeError("expected external_agent_replies row tuple")
        qid, uuid_val, inbox_val, content_val, key_val, created_val = raw_row[:6]
        suggestions = _decode_str_tuple(_require_str(raw_row[6])) if len(raw_row) > 6 else ()
        read_at = _optional_str(raw_row[7]) if len(raw_row) > 7 else None
        return cls(
            id=_require_int(qid),
            agent_uuid=_require_str(uuid_val),
            inbox_id=_optional_int(inbox_val),
            content=_require_str(content_val),
            reply_key=_require_str(key_val),
            created_at=_require_str(created_val),
            suggestions=suggestions,
            read_at=read_at,
        )


def display_to_user(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    content: str | None,
    suggestions: Sequence[str] = (),
    inbox_id: int | None = None,
    reply_key: str,
    now: str,
) -> ExternalReplyItem:
    validated = PublishMessage(content=content, suggestions=list(suggestions))
    stored_content = "" if validated.content is None else validated.content
    existing_raw = object_of(
        conn.execute(
            """
            SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
            FROM external_agent_replies WHERE reply_key = ?
            """,
            (reply_key,),
        ).fetchone
    )
    if existing_raw is not None:
        return ExternalReplyItem.from_row(existing_raw)
    suggestions_json = json.dumps(validated.suggestions, separators=(",", ":"))
    cursor = conn.execute(
        """
        INSERT INTO external_agent_replies (
            agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL)
        """,
        (agent_uuid, inbox_id, stored_content, reply_key, now, suggestions_json),
    )
    _ = append_sync_event(
        conn,
        kind="external_reply",
        entity_key=reply_key,
        payload={
            "agent_uuid": agent_uuid,
            "inbox_id": inbox_id,
            "content": stored_content,
            "reply_key": reply_key,
            "created_at": now,
            "suggestions_json": suggestions_json,
            "read_at": None,
        },
        updated_at=now,
        compact_entity=False,
    )
    raw = object_of(
        conn.execute(
            """
            SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
            FROM external_agent_replies WHERE id = ?
            """,
            (int(cursor.lastrowid or 0),),
        ).fetchone
    )
    return ExternalReplyItem.from_row(raw)


def list_displays(
    conn: sqlite3.Connection, agent_uuid: str, *, limit: int = 50
) -> list[ExternalReplyItem]:
    clamped_limit = max(1, min(limit, 500))
    rows = object_sequence(
        conn.execute(
            """
            SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
            FROM external_agent_replies
            WHERE agent_uuid = ?
            ORDER BY id DESC LIMIT ?
            """,
            (agent_uuid, clamped_limit),
        ).fetchall()
    )
    return [ExternalReplyItem.from_row(row) for row in rows]


def mark_displays_read(
    conn: sqlite3.Connection,
    agent_uuid: str,
    *,
    up_to_id: int | None = None,
    now: str,
) -> int:
    rows = object_sequence(
        conn.execute(
            """
            SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
            FROM external_agent_replies
            WHERE agent_uuid = ? AND read_at IS NULL AND (? IS NULL OR id <= ?)
            ORDER BY id ASC
            """,
            (agent_uuid, up_to_id, up_to_id),
        ).fetchall()
    )
    if not rows:
        return 0
    cursor = conn.execute(
        """
        UPDATE external_agent_replies
        SET read_at = ?
        WHERE agent_uuid = ? AND read_at IS NULL AND (? IS NULL OR id <= ?)
        """,
        (now, agent_uuid, up_to_id, up_to_id),
    )
    for raw_row in rows:
        item = ExternalReplyItem.from_row(raw_row)
        _ = append_sync_event(
            conn,
            kind="external_reply",
            entity_key=item.reply_key,
            payload={
                "agent_uuid": item.agent_uuid,
                "inbox_id": item.inbox_id,
                "content": item.content,
                "reply_key": item.reply_key,
                "created_at": item.created_at,
                "suggestions_json": json.dumps(list(item.suggestions), separators=(",", ":")),
                "read_at": now,
            },
            updated_at=now,
            compact_entity=False,
        )
    return max(0, cursor.rowcount)


def unread_display_count(conn: sqlite3.Connection, agent_uuid: str) -> int:
    raw = object_of(
        conn.execute(
            """
            SELECT COUNT(*)
            FROM external_agent_replies
            WHERE agent_uuid = ? AND read_at IS NULL
            """,
            (agent_uuid,),
        ).fetchone
    )
    match raw:
        case (int() as count,) if not isinstance(count, bool):
            return count
        case None:
            return 0
        case _:
            raise TypeError("expected integer COUNT(*) result")


def read_latest_reply(conn: sqlite3.Connection, agent_uuid: str) -> ExternalReplyItem | None:
    raw = object_of(
        conn.execute(
            """
            SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
            FROM external_agent_replies WHERE agent_uuid = ? ORDER BY id DESC LIMIT 1
            """,
            (agent_uuid,),
        ).fetchone
    )
    return None if raw is None else ExternalReplyItem.from_row(raw)
