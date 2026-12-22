"""The schema owner for `state/agents/<uuid>/agent.db`."""

from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema
from meiva_meta_harness.storage.schemas.shared import AGENT_MESSAGE_OUTBOX_DDL, SCHEDULES_DDL
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    HOST_PROJECTED_TURNS_V4_DDL,
    TIMELINE_V4_TABLES_DDL,
)

AGENT_DB_VERSION: Final[int] = 6

# The turn record's open part, and the index that dates an Agent by its turns.
_OPEN_TURN_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE host_open_turn (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    harness TEXT NOT NULL CHECK (harness IN ('meiva', 'claude_code', 'codex', 'antigravity')),
    session_id TEXT,
    provider_turn_id TEXT NOT NULL CHECK (length(provider_turn_id) > 0),
    started_at TEXT,
    active_at TEXT
) STRICT
""",
    """
CREATE INDEX idx_host_projected_turns_activity
    ON host_projected_turns (COALESCE(ended_at, started_at))
""",
)

_BACKGROUND_COLUMN: Final[str] = (
    "background_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(background_json))"
)


def _one_turn_record(conn: Connection) -> None:
    """Version 5 to 6: turns in progress are part of the turn record, the last activity is
    read from it, and reported background work lives beside the Bridge status."""
    for statement in _OPEN_TURN_DDL:
        _ = conn.execute(statement)
    _ = conn.execute("DROP TABLE host_directory_activity")
    _ = conn.execute(f"ALTER TABLE host_bridge_status ADD COLUMN {_BACKGROUND_COLUMN}")


_DDL: Final[str] = f"""
CREATE TABLE host_authority (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cluster_id TEXT NOT NULL,
    agent TEXT NOT NULL
) STRICT;

CREATE TABLE host_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT NOT NULL CHECK (delivery IN ('steer', 'queue'))
) STRICT;

CREATE TABLE host_inbox_received (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id) ON DELETE CASCADE,
    received_at TEXT NOT NULL
) STRICT;

CREATE TABLE host_inbox_receipts (
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
    inbox_operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (principal, operation_key)
) STRICT, WITHOUT ROWID;

CREATE INDEX idx_host_inbox_delivery_id
ON host_inbox (delivery, id);

CREATE TABLE host_delivery_batch (
    input_key TEXT PRIMARY KEY CHECK (length(input_key) = 64),
    inbox_ids TEXT NOT NULL CHECK (json_valid(inbox_ids)),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE host_delivery_interrupt_result (
    reason_inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    stopped_inbox_id INTEGER,
    stopped_turn_id TEXT,
    CHECK (stopped_turn_id IS NULL OR length(stopped_turn_id) > 0)
) STRICT;

{TIMELINE_V4_TABLES_DDL}
CREATE TABLE publication_read_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    seen_seq INTEGER NOT NULL CHECK (seen_seq >= 0),
    manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
    manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
        manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
    )
) STRICT;

CREATE TABLE host_agent_steps (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    goal TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE host_chat_attachments (
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size > 0),
    received INTEGER NOT NULL CHECK (received >= 0 AND received <= size),
    data BLOB NOT NULL,
    claimed INTEGER NOT NULL DEFAULT 0 CHECK (claimed IN (0, 1)),
    UNIQUE (id)
) STRICT;

{HOST_PROJECTED_TURNS_V4_DDL}
CREATE TABLE host_projected_turn_inputs (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    UNIQUE (turn_key, ordinal)
) STRICT;

CREATE TABLE host_projection_gaps (
    gap_key TEXT PRIMARY KEY CHECK (length(gap_key) = 64),
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL CHECK (length(source_ref) > 0),
    detail TEXT NOT NULL CHECK (length(detail) > 0),
    observed_at TEXT NOT NULL
) STRICT;

CREATE TABLE host_harness_process (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    pid INTEGER NOT NULL CHECK (pid > 1),
    pgid INTEGER NOT NULL CHECK (pgid = pid),
    started_at REAL NOT NULL CHECK (started_at > 0)
) STRICT;

{";".join(_OPEN_TURN_DDL)};

CREATE TABLE host_llm_usage_ledger (
    call_id TEXT PRIMARY KEY,
    turn_inbox_id INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    billing_mode TEXT NOT NULL CHECK (billing_mode IN ('subscription', 'api')),
    model TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls >= 1),
    tokens_in INTEGER NOT NULL CHECK (tokens_in >= 0),
    tokens_out INTEGER NOT NULL CHECK (tokens_out >= 0),
    tokens_reasoning INTEGER NOT NULL CHECK (tokens_reasoning >= 0),
    cache_read INTEGER,
    cache_write_5m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_5m >= 0),
    cache_write_1h INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_1h >= 0),
    cache_write_30m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_30m >= 0),
    cost_usd REAL,
    priced INTEGER NOT NULL CHECK (priced IN (0, 1))
) STRICT;

CREATE INDEX idx_host_llm_usage_ledger_occurred_at
    ON host_llm_usage_ledger (occurred_at);

CREATE TABLE host_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item TEXT NOT NULL,
    resolution TEXT CHECK (resolution IN ('answered', 'skipped', 'withdrawn')),
    answer TEXT
) STRICT;

CREATE TABLE host_question_operations (
    action TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (action, operation_key)
) STRICT, WITHOUT ROWID;

CREATE TABLE user_chat_visibility (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    hidden INTEGER NOT NULL CHECK (hidden IN (0, 1))
) STRICT;

CREATE TABLE user_agent_label (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    label TEXT
) STRICT;

CREATE TABLE host_bridge_home (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;

CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32),
    generation INTEGER CHECK (generation IS NULL OR (binding_id IS NOT NULL AND generation > 0)),
    operation_id TEXT CHECK (operation_id IS NULL OR operation_id <> '')
) STRICT;

CREATE TABLE host_client_admission (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_client_inbox_ack(inbox_id),
    provider TEXT NOT NULL CHECK (provider <> ''),
    native_key TEXT NOT NULL CHECK (length(native_key) BETWEEN 1 AND 256),
    UNIQUE (provider, native_key)
) STRICT;

CREATE TABLE host_bridge_inbox_offer (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    inbox_id INTEGER NOT NULL REFERENCES host_inbox(id),
    content TEXT NOT NULL,
    PRIMARY KEY (binding_id, generation, inbox_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_bridge_event (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    seq INTEGER NOT NULL CHECK (seq > 0),
    event_id TEXT NOT NULL,
    digest BLOB NOT NULL CHECK (length(digest) = 32),
    arp_event TEXT CHECK (arp_event IS NULL OR json_valid(arp_event)),
    PRIMARY KEY (binding_id, generation, seq),
    UNIQUE (binding_id, generation, event_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_bridge_status (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    status TEXT NOT NULL CHECK (status IN ('running', 'idle', 'unavailable')),
    {_BACKGROUND_COLUMN},
    PRIMARY KEY (binding_id, generation)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_record_free_client (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;

{SCHEDULES_DDL}

{AGENT_MESSAGE_OUTBOX_DDL}
"""

AGENT_DB: Final[SqliteSchema] = SqliteSchema(
    version=AGENT_DB_VERSION,
    ddl=_DDL,
    migrations=((5, 6, _one_turn_record),),
)
