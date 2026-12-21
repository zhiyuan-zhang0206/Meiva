"""The schema owner for `state/agents/<uuid>/agent.db`."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

AGENT_MESSAGE_OUTBOX_DDL: Final[str] = """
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


CREATE INDEX agent_message_outbox_pending
    ON agent_message_outbox (last_attempt, queue_id) WHERE inbox_id IS NULL;
"""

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

CREATE TABLE agent_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL UNIQUE CHECK (source_key <> ''),
    runtime_source_key BLOB CHECK (runtime_source_key IS NULL OR length(runtime_source_key) = 32),
    mode TEXT NOT NULL CHECK (mode IN ('naive', 'prefix')),
    content TEXT,
    suggestions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (runtime_source_key IS NULL OR content IS NULL)
);

CREATE TABLE agent_timeline_row (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('inbox', 'publication', 'reply')),
    inbox_id INTEGER REFERENCES host_inbox (id),
    publication_id INTEGER REFERENCES agent_publications (id),
    CHECK (
        (kind = 'inbox' AND inbox_id IS NOT NULL AND publication_id IS NULL)
        OR (
            kind IN ('publication', 'reply')
            AND publication_id IS NOT NULL AND inbox_id IS NULL
        )
    )
) STRICT;

CREATE UNIQUE INDEX idx_agent_timeline_row_inbox
ON agent_timeline_row (inbox_id) WHERE inbox_id IS NOT NULL;

CREATE UNIQUE INDEX idx_agent_timeline_row_publication
ON agent_timeline_row (publication_id) WHERE publication_id IS NOT NULL;

CREATE INDEX idx_agent_timeline_row_publication_seq
ON agent_timeline_row (seq) WHERE publication_id IS NOT NULL;

CREATE TABLE publication_read_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    seen_seq INTEGER NOT NULL CHECK (seen_seq >= 0),
    manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
    manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
        manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
    )
) STRICT;

CREATE TABLE host_prior_chat_messages (
    agent TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position > 0),
    id TEXT NOT NULL CHECK (length(id) = 64 AND id NOT GLOB '*[^0-9a-f]*'),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL CHECK (length(CAST(content AS BLOB)) > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent, position),
    UNIQUE (agent, id)
) STRICT, WITHOUT ROWID;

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

CREATE TABLE host_projected_turns (
    turn_key TEXT PRIMARY KEY CHECK (length(turn_key) > 0),
    origin TEXT NOT NULL CHECK (origin IN ('input', 'harness')),
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'interrupted')),
    result_json TEXT NOT NULL,
    publication_id INTEGER UNIQUE REFERENCES agent_publications (id),
    failure_reason TEXT,
    failure_detail TEXT,
    started_at TEXT,
    ended_at TEXT,
    projection_version INTEGER NOT NULL CHECK (projection_version > 0),
    CHECK (publication_id IS NULL OR status = 'completed'),
    CHECK (failure_reason IS NULL OR failure_reason IN ('interrupted', 'provider_failed')),
    CHECK (status <> 'completed' OR (failure_reason IS NULL AND failure_detail IS NULL)),
    CHECK (status <> 'failed' OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR failure_reason IS NOT NULL),
    CHECK (failure_detail IS NULL OR length(failure_detail) > 0)
) STRICT;

CREATE TABLE host_projected_turn_inputs (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    UNIQUE (turn_key, ordinal)
) STRICT;

CREATE TABLE host_projected_work_steps (
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    item_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    ordinal INTEGER,
    UNIQUE (turn_key, item_id)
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

CREATE TABLE host_directory_activity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    revision INTEGER NOT NULL CHECK (revision > 0),
    last_active_at TEXT NOT NULL
) STRICT;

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

CREATE TABLE host_bridge_projection (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    provider_turn_id TEXT NOT NULL,
    provider_item_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position > 0),
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    PRIMARY KEY (binding_id, generation, provider_turn_id, provider_item_id),
    UNIQUE (binding_id, generation, position)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_bridge_projection_epoch (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    seq INTEGER NOT NULL CHECK (seq > 0),
    PRIMARY KEY (binding_id, generation)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_bridge_status (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    status TEXT NOT NULL CHECK (status IN ('running', 'idle', 'unavailable')),
    PRIMARY KEY (binding_id, generation)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_record_free_client (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;

{SCHEDULES_DDL}

{AGENT_MESSAGE_OUTBOX_DDL}
"""

AGENT_DB: Final[SqliteSchema] = SqliteSchema(version=3, ddl=_DDL)
