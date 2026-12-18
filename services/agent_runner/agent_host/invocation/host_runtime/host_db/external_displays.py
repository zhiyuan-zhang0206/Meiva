from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TypeGuard

from base.agents.inbox.host_write import OperationKey, OperationKeyConflictError
from base.agents.to_user.delivery.inline import visible_inline_content
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ChatViewWrite,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.user_delivery import PublishMessage
from base.cluster.authority.peer_contract.trust import canonical_json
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
    replayed: bool = False

    @property
    def public_content(self) -> str | None:
        return visible_inline_content(self.content)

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
        existing = ExternalReplyItem.from_row(existing_raw)
        if existing.agent_uuid != agent_uuid:
            raise OperationKeyConflictError("Operation key identifies a different publication")
        return replace(existing, replayed=True)
    inbox_id = _local_inbox_reference(conn, agent_uuid, inbox_id)
    suggestions_json = json.dumps(validated.suggestions, separators=(",", ":"))
    prev_visible_count = _latest_publication_id(conn, agent_uuid)
    cursor = conn.execute(
        """
        INSERT INTO external_agent_replies (
            agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL)
        """,
        (agent_uuid, inbox_id, stored_content, reply_key, now, suggestions_json),
    )
    if visible_inline_content(stored_content) is not None:
        _clamp_legacy_seen_id(conn, agent_uuid, max_prev_seen=prev_visible_count, now=now)
    _ = append_sync_event(
        conn,
        kind="external_reply",
        entity_key=reply_key,
        payload={
            "agent_uuid": agent_uuid,
            **({"inbox_id": inbox_id} if inbox_id is not None else {}),
            "content": stored_content,
            "reply_key": reply_key,
            "created_at": now,
            "suggestions_json": suggestions_json,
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


def _local_inbox_reference(
    conn: sqlite3.Connection, agent_uuid: str, inbox_id: int | None
) -> int | None:
    if inbox_id is None or not 0 < inbox_id <= MAX_SEQ:
        return None
    cursor = conn.execute(
        "SELECT 1 FROM external_agent_inbox WHERE id = ? AND agent_uuid = ?",
        (inbox_id, agent_uuid),
    )
    return inbox_id if cursor.fetchone() is not None else None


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


def visible_publication_ids(conn: sqlite3.Connection, agent_uuid: str) -> dict[int, int]:
    rows = object_sequence(
        conn.execute(
            """
            SELECT id, content
            FROM external_agent_replies
            WHERE agent_uuid = ?
            ORDER BY created_at ASC, reply_key ASC
            """,
            (agent_uuid,),
        ).fetchall()
    )
    pub_ids: dict[int, int] = {}
    seq = 0
    for raw in rows:
        if not _is_row_tuple(raw) or len(raw) != 2:
            raise TypeError("expected external_agent_replies id/content tuple")
        row_id = _require_int(raw[0])
        content = _require_str(raw[1])
        if visible_inline_content(content) is not None:
            seq += 1
            pub_ids[row_id] = seq
    return pub_ids


def _latest_publication_id(conn: sqlite3.Connection, agent_uuid: str) -> int:
    return len(visible_publication_ids(conn, agent_uuid))


def _clamp_legacy_seen_id(
    conn: sqlite3.Connection, agent_uuid: str, *, max_prev_seen: int, now: str
) -> None:
    _ = conn.execute(
        """
        UPDATE external_chat_view
        SET seen_id = ?, updated_at = ?
        WHERE agent_uuid = ? AND seen_id > ?
        """,
        (max_prev_seen, now, agent_uuid, max_prev_seen),
    )


def _read_chat_view_row(
    conn: sqlite3.Connection, agent_uuid: str
) -> tuple[int, int, int | None, int]:
    raw = object_of(
        conn.execute(
            """
            SELECT hidden, seen_id, manual_unread_revision, next_revision
            FROM external_chat_view
            WHERE agent_uuid = ?
            """,
            (agent_uuid,),
        ).fetchone
    )
    if raw is None:
        return 0, 0, None, 1
    if not _is_row_tuple(raw) or len(raw) != 4:
        raise TypeError("expected external_chat_view row tuple")
    return (
        _require_int(raw[0]),
        _require_int(raw[1]),
        _optional_int(raw[2]),
        _require_int(raw[3]),
    )


def read_external_chat_view(conn: sqlite3.Connection, agent_uuid: str) -> ChatViewState:
    hidden, seen_id, manual_rev, _ = _read_chat_view_row(conn, agent_uuid)
    latest_reply = _latest_publication_id(conn, agent_uuid)
    effective_seen = min(seen_id, latest_reply)
    return ChatViewState(
        hidden=bool(hidden),
        unread=manual_rev is not None or latest_reply > effective_seen,
        seen_id=str(effective_seen),
        manual_unread_revision=None if manual_rev is None else str(manual_rev),
    )


def _mutate_external_chat_view(
    conn: sqlite3.Connection, agent_uuid: str, command: ChatViewWrite, *, now: str
) -> None:
    match command:
        case SetChatVisibility(hidden=hidden):
            _ = conn.execute(
                """
                INSERT INTO external_chat_view (
                    agent_uuid, hidden, seen_id, manual_unread_revision, next_revision, updated_at
                ) VALUES (?, ?, 0, NULL, 1, ?)
                ON CONFLICT(agent_uuid) DO UPDATE SET
                    hidden = excluded.hidden,
                    updated_at = excluded.updated_at
                """,
                (agent_uuid, int(hidden), now),
            )
        case AdvanceChatSeen(up_to_id=position):
            pos = int(position)
            latest_reply = _latest_publication_id(conn, agent_uuid)
            if not 0 < pos <= latest_reply:
                raise ValueError("seen position must be within the agent's newest delivery")
            _ = conn.execute(
                """
                INSERT INTO external_chat_view (
                    agent_uuid, hidden, seen_id, manual_unread_revision, next_revision, updated_at
                ) VALUES (?, 0, ?, NULL, 1, ?)
                ON CONFLICT(agent_uuid) DO UPDATE SET
                    seen_id = CASE
                        WHEN external_chat_view.seen_id > ? THEN excluded.seen_id
                        ELSE MAX(external_chat_view.seen_id, excluded.seen_id)
                    END,
                    updated_at = excluded.updated_at
                """,
                (agent_uuid, pos, now, latest_reply),
            )
        case MarkChatUnread():
            _ = conn.execute(
                """
                INSERT INTO external_chat_view (
                    agent_uuid, hidden, seen_id, manual_unread_revision, next_revision, updated_at
                ) VALUES (?, 0, 0, 1, 2, ?)
                ON CONFLICT(agent_uuid) DO UPDATE SET
                    manual_unread_revision = external_chat_view.next_revision,
                    next_revision = external_chat_view.next_revision + 1,
                    updated_at = excluded.updated_at
                """,
                (agent_uuid, now),
            )
        case ClearChatUnread(observed_revision=revision):
            _ = conn.execute(
                """
                UPDATE external_chat_view
                SET manual_unread_revision = NULL,
                    updated_at = ?
                WHERE agent_uuid = ? AND manual_unread_revision = ?
                """,
                (now, agent_uuid, int(revision)),
            )


def write_external_chat_view(
    conn: sqlite3.Connection, agent_uuid: str, command: ChatViewWrite, *, now: str
) -> ChatViewState:
    key = OperationKey(command.operation_key).value
    command_json = canonical_json(
        command.model_dump(mode="json", exclude={"operation_key"})
    ).decode("utf-8")
    existing = object_of(
        conn.execute(
            """
            SELECT command_json
            FROM external_chat_view_ops
            WHERE agent_uuid = ? AND operation_key = ?
            """,
            (agent_uuid, key),
        ).fetchone
    )
    if existing is not None:
        if not _is_row_tuple(existing) or len(existing) != 1:
            raise TypeError("expected external_chat_view_ops row tuple")
        if _require_str(existing[0]) != command_json:
            raise OperationKeyConflictError("Operation key identifies a different view change")
        return read_external_chat_view(conn, agent_uuid)

    _ = conn.execute("SAVEPOINT external_chat_view_write")
    try:
        _mutate_external_chat_view(conn, agent_uuid, command, now=now)
        view = read_external_chat_view(conn, agent_uuid)
        _ = conn.execute(
            """
            INSERT INTO external_chat_view_ops (
                agent_uuid, operation_key, command_json, response_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (agent_uuid, key, command_json, view.model_dump_json(), now),
        )
        hidden, seen_id, manual_rev, next_rev = _read_chat_view_row(conn, agent_uuid)
        _ = append_sync_event(
            conn,
            kind="external_chat_view",
            entity_key=agent_uuid,
            payload={
                "agent_uuid": agent_uuid,
                "hidden": hidden,
                "seen_id": seen_id,
                "manual_unread_revision": manual_rev,
                "next_revision": next_rev,
                "updated_at": now,
            },
            updated_at=now,
            compact_entity=True,
        )
        _ = conn.execute("RELEASE external_chat_view_write")
    except BaseException:
        if conn.in_transaction:
            try:
                _ = conn.execute("ROLLBACK TO external_chat_view_write")
                _ = conn.execute("RELEASE external_chat_view_write")
            except sqlite3.Error:
                conn.close()
                raise
        raise
    return view


def read_latest_reply(conn: sqlite3.Connection, agent_uuid: str) -> ExternalReplyItem | None:
    cursor = conn.execute(
        """
        SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
        FROM external_agent_replies WHERE agent_uuid = ? ORDER BY id DESC
        """,
        (agent_uuid,),
    )
    while (raw := object_of(cursor.fetchone)) is not None:
        reply = ExternalReplyItem.from_row(raw)
        if reply.public_content is not None:
            return reply
    return None
