"""Timeline v4 SQLite DDL definitions matching the locked wire enums.

`test_v4_store.py` asserts that every `CHECK (... IN (...))` clause stays synchronized with
`TimelineItemKind`, `TimelineItemStatus`, `TimelineBodyState`, and `Harness`.
"""

from __future__ import annotations

from typing import Final

TIMELINE_V4_VERSION: Final[int] = 4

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
    user_facing INTEGER NOT NULL CHECK (user_facing IN (0, 1)),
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

CREATE INDEX idx_timeline_items_user_facing_seq
    ON timeline_items (seq) WHERE user_facing = 1;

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
