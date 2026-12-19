"""DDL fragments shared by more than one SQLite database schema owner."""

from __future__ import annotations

from typing import Final

SCHEDULES_DDL: Final[str] = """
CREATE TABLE schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('at', 'cron', 'every')),
    run_at TEXT,
    cron_expr TEXT,
    interval_seconds INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 30),
    timezone TEXT NOT NULL CHECK (length(timezone) > 0),
    action TEXT NOT NULL CHECK (action IN ('message', 'script')),
    target_agent_uuid TEXT,
    message TEXT,
    script_ref TEXT,
    script_text TEXT,
    created_by TEXT,
    timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    next_fire_at TEXT,
    last_fired_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((trigger_kind = 'at') = (run_at IS NOT NULL)),
    CHECK ((trigger_kind = 'cron') = (cron_expr IS NOT NULL)),
    CHECK ((trigger_kind = 'every') = (interval_seconds IS NOT NULL)),
    CHECK ((action = 'message') = (message IS NOT NULL AND target_agent_uuid IS NOT NULL)),
    CHECK ((action = 'script') = (script_ref IS NOT NULL OR script_text IS NOT NULL)),
    CHECK (script_ref IS NULL OR (script_text IS NULL AND script_ref LIKE 'builtin:%')),
    CHECK (enabled = (next_fire_at IS NOT NULL))
) STRICT;
"""

AGENT_MESSAGE_OUTBOX_TABLE_DDL: Final[str] = """
CREATE TABLE agent_message_outbox (
    queue_id INTEGER PRIMARY KEY,
    operation_key TEXT NOT NULL UNIQUE,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT CHECK (delivery IN ('steer', 'queue')),
    digest TEXT NOT NULL,
    last_attempt INTEGER NOT NULL DEFAULT 0,
    inbox_id INTEGER CHECK (inbox_id > 0),
    ack_digest TEXT,
    CHECK ((inbox_id IS NULL) = (ack_digest IS NULL))
) STRICT;
"""

AGENT_MESSAGE_OUTBOX_PENDING_INDEX_DDL: Final[str] = """
CREATE INDEX agent_message_outbox_pending
    ON agent_message_outbox (last_attempt, queue_id) WHERE inbox_id IS NULL;
"""

# A message no host or external agent can take: moved here with its reason, never retried.
# It stays listed until a user deletes the row.
AGENT_MESSAGE_DEAD_LETTER_TABLE_DDL: Final[str] = """
CREATE TABLE agent_message_dead_letter (
    operation_key TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT CHECK (delivery IN ('steer', 'queue')),
    digest TEXT NOT NULL,
    reason TEXT NOT NULL
) STRICT;
"""

AGENT_MESSAGE_OUTBOX_DDL: Final[str] = "\n".join(
    (
        AGENT_MESSAGE_OUTBOX_TABLE_DDL,
        AGENT_MESSAGE_OUTBOX_PENDING_INDEX_DDL,
        AGENT_MESSAGE_DEAD_LETTER_TABLE_DDL,
    )
)

HOST_INTERRUPT_INTENTS_DDL: Final[str] = """
CREATE TABLE host_interrupt_intents (
    operation_key TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    digest TEXT NOT NULL,
    inbox_id INTEGER
) STRICT;
"""
