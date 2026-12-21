"""Timeline v4 SQLite DDL definitions matching the locked wire enums.

`test_v4_store.py` asserts that every `CHECK (... IN (...))` clause stays synchronized with
`TimelineItemKind`, `TimelineItemStatus`, `TimelineBodyState`, and `Harness`.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Final, TypeGuard

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence

TIMELINE_V4_VERSION: Final[int] = 4
TIMELINE_V5_VERSION: Final[int] = 5

DROPPED_V3_TIMELINE_TABLES: Final[tuple[str, ...]] = (
    "agent_timeline_row",
    "agent_publications",
    "host_prior_chat_messages",
    "host_projected_work_steps",
    "host_bridge_projection",
    "host_bridge_projection_epoch",
)

TIMELINE_V4_TABLES_DDL: Final[str] = """
CREATE TABLE timeline_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    rev INTEGER NOT NULL DEFAULT 0 CHECK (rev >= 0)
) STRICT;

CREATE TABLE timeline_items (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    rev INTEGER NOT NULL CHECK (rev > 0),
    item_id TEXT NOT NULL UNIQUE CHECK (length(item_id) BETWEEN 1 AND 512),
    turn_id TEXT CHECK (turn_id IS NULL OR length(turn_id) BETWEEN 1 AND 256),
    parent_item_id TEXT CHECK (parent_item_id IS NULL OR length(parent_item_id) BETWEEN 1 AND 512),
    kind TEXT NOT NULL CHECK (kind IN (
        'user_message',
        'assistant_message',
        'reasoning',
        'tool_call',
        'tool_call_output',
        'system_note'
    )),
    status TEXT NOT NULL CHECK (status IN (
        'pending',
        'streaming',
        'completed',
        'failed',
        'interrupted'
    )),
    note_type TEXT CHECK (note_type IS NULL OR length(note_type) BETWEEN 1 AND 64),
    note_harness TEXT CHECK (note_harness IS NULL OR note_harness IN (
        'meiva',
        'claude_code',
        'codex',
        'antigravity'
    )),
    source TEXT,
    show_timestamp INTEGER NOT NULL DEFAULT 1 CHECK (show_timestamp IN (0, 1)),
    payload TEXT NOT NULL,
    body_state TEXT NOT NULL DEFAULT 'available' CHECK (body_state IN (
        'available',
        'unavailable',
        'truncated'
    )),
    created_at TEXT,
    started_at TEXT,
    ended_at TEXT,
    inbox_id INTEGER UNIQUE REFERENCES host_inbox (id),
    source_key TEXT UNIQUE CHECK (source_key IS NULL OR source_key <> ''),
    meta_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta_json)),
    CHECK (note_type IS NULL OR kind = 'system_note'),
    CHECK (note_harness IS NULL OR (kind = 'system_note' AND note_type IS NOT NULL))
) STRICT;

CREATE INDEX idx_timeline_items_rev
    ON timeline_items (rev);

CREATE INDEX idx_timeline_items_turn_seq
    ON timeline_items (turn_id, seq) WHERE turn_id IS NOT NULL;

CREATE INDEX idx_timeline_items_active
    ON timeline_items (seq) WHERE status IN ('pending', 'streaming');

CREATE INDEX idx_timeline_items_parent
    ON timeline_items (parent_item_id) WHERE parent_item_id IS NOT NULL;

CREATE INDEX idx_timeline_items_note_type
    ON timeline_items (note_harness, note_type, seq) WHERE kind = 'system_note';
"""

HOST_PROJECTED_TURNS_V4_DDL: Final[str] = """
CREATE TABLE host_projected_turns (
    turn_key TEXT PRIMARY KEY CHECK (length(turn_key) > 0),
    origin TEXT NOT NULL CHECK (origin IN ('input', 'harness')),
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'interrupted')),
    result_json TEXT NOT NULL,
    reply_item_id TEXT UNIQUE REFERENCES timeline_items (item_id),
    failure_reason TEXT,
    failure_detail TEXT,
    started_at TEXT,
    ended_at TEXT,
    projection_version INTEGER NOT NULL CHECK (projection_version > 0),
    CHECK (reply_item_id IS NULL OR status = 'completed'),
    CHECK (failure_reason IS NULL OR failure_reason IN ('interrupted', 'provider_failed')),
    CHECK (status <> 'completed' OR (failure_reason IS NULL AND failure_detail IS NULL)),
    CHECK (status <> 'failed' OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR length(failure_detail) > 0)
) STRICT;
"""

DROP_HOST_PROJECTED_TURNS_SQL: Final[str] = "DROP TABLE host_projected_turns"
DROP_V3_TIMELINE_TABLES_SQL: Final[tuple[str, ...]] = (
    "DROP TABLE IF EXISTS agent_timeline_row",
    "DROP TABLE IF EXISTS agent_publications",
    "DROP TABLE IF EXISTS host_prior_chat_messages",
    "DROP TABLE IF EXISTS host_projected_work_steps",
    "DROP TABLE IF EXISTS host_bridge_projection",
    "DROP TABLE IF EXISTS host_bridge_projection_epoch",
)

TIMELINE_V4_TO_V5_DROP_SQL: Final[tuple[str, ...]] = (
    "DROP INDEX IF EXISTS idx_timeline_items_user_facing_seq",
    "ALTER TABLE timeline_items DROP COLUMN user_facing",
)


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _has_user_facing_column(conn: sqlite3.Connection) -> bool:
    rows = object_sequence(conn.execute("PRAGMA table_info(timeline_items)").fetchall())
    for row in rows:
        if not _is_row_tuple(row) or len(row) < 2 or not isinstance(row[1], str):
            raise ValueError("Malformed PRAGMA table_info(timeline_items) row")
        if row[1] == "user_facing":
            return True
    return False


def _backfill_v4_assistant_meta(
    item_id: str, source: str | None, user_facing: int, meta_json: str
) -> str | None:
    parsed = object_of(json.loads, meta_json)
    if not is_object_dict(parsed):
        raise ValueError(f"Malformed meta_json on timeline_items row {item_id!r}")
    updated = dict(parsed)
    changed = False
    if item_id.startswith("br:"):
        if updated.get("reply_mode") != "bridge":
            updated["reply_mode"] = "bridge"
            changed = True
    elif user_facing == 1:
        # Historical v4 visible rows already had visibility prefixes stripped on write;
        # record `reply_mode = "naive"` so read-time evaluation preserves them verbatim.
        if updated.get("reply_mode") != "naive":
            updated["reply_mode"] = "naive"
            changed = True
    elif (
        source == "native"
        and "reply_mode" not in updated
        and not updated.get("explicit_visibility")
    ):
        pass
    elif updated.get("reply_mode") != "prefix":
        updated["reply_mode"] = "prefix"
        changed = True
    if not changed:
        return None
    return json.dumps(updated, separators=(",", ":"), ensure_ascii=False)


def upgrade_timeline_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Idempotently migrate a v4 `timeline_items` table to faithful raw v5 storage.

    Backfills objective provenance (`reply_mode`) into `meta_json` for historical
    `assistant_message` rows before dropping `idx_timeline_items_user_facing_seq`
    and `timeline_items.user_facing`.
    """
    if not _has_user_facing_column(conn):
        return
    rows = object_sequence(
        conn.execute(
            "SELECT seq, item_id, source, user_facing, meta_json "
            "FROM timeline_items WHERE kind = 'assistant_message'"
        ).fetchall()
    )
    updates: list[tuple[str, int]] = []
    for row in rows:
        match row:
            case (
                int() as seq,
                str() as item_id,
                (str() | None) as source,
                int() as user_facing,
                str() as meta_json,
            ) if user_facing in (0, 1):
                new_meta = _backfill_v4_assistant_meta(item_id, source, user_facing, meta_json)
                if new_meta is not None:
                    updates.append((new_meta, seq))
            case _:
                raise ValueError("Malformed v4 timeline_items row during v4->v5 upgrade")
    if updates:
        _ = conn.executemany(
            "UPDATE timeline_items SET meta_json = ? WHERE seq = ?",
            updates,
        )
    for sql in TIMELINE_V4_TO_V5_DROP_SQL:
        _ = conn.execute(sql)
