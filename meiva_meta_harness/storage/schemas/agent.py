"""The schema owner for `state/agents/<uuid>/agent.db`."""

import re
from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.storage.schemas.inbox_migration import (
    HOST_INBOX_DDL,
    migrate_agent_inbox,
)
from meiva_meta_harness.storage.schemas.shared import SCHEDULES_DDL
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    HOST_PROJECTED_TURNS_V4_DDL,
    TIMELINE_V4_TABLES_DDL,
)

_BEFORE_ONE_RECORD: Final[int] = 12
_BEFORE_THE_BACKLOG: Final[int] = 13
AGENT_DB_VERSION: Final[int] = 14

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


def _gaps_only_in_the_timeline(conn: Connection) -> None:
    """Version 6 to 7: an unreadable record is reported by its timeline item alone."""
    _ = conn.execute("DROP TABLE host_projection_gaps")


_CLIENT_INBOX_ACK_DDL: Final[str] = """
CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32),
    operation_id TEXT CHECK (operation_id IS NULL OR operation_id <> ''),
    provider TEXT CHECK (provider <> ''),
    native_key TEXT CHECK (length(native_key) BETWEEN 1 AND 256),
    CHECK ((provider IS NULL) = (native_key IS NULL)),
    UNIQUE (provider, native_key)
) STRICT
"""

_BRIDGE_STATUS_DDL: Final[str] = f"""
CREATE TABLE host_bridge_status (
    binding_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('running', 'idle', 'unavailable')),
    {_BACKGROUND_COLUMN}
) STRICT, WITHOUT ROWID
"""


_RECORD_ITEM_ID: Final = re.compile(r"(br:[0-9a-f]{32}:).*:(h\d+\.\d+\.\d+)")


def _key_record_items_by_offset(conn: Connection) -> None:
    """A Claude or Antigravity item is named by its place in the record alone. The Bridge now
    reads the whole record again, and the turn in an old name may not be the one it derives."""
    for column in ("item_id", "source_key", "parent_item_id"):
        rows = conn.execute(
            f"SELECT seq, {column} FROM timeline_items WHERE {column} LIKE 'br:%' ORDER BY seq DESC"  # noqa: S608
        ).fetchall()
        for row in object_sequence(rows):
            match row:
                case (int() as seq, str() as old):
                    found = _RECORD_ITEM_ID.fullmatch(old)
                case _:
                    raise ValueError("Malformed timeline item id row")
            if found is not None:
                # A second row of one record item keeps its name; the newest takes the short one.
                _ = conn.execute(
                    f"UPDATE OR IGNORE timeline_items SET {column} = ? WHERE seq = ?",  # noqa: S608
                    (found[1] + found[2], seq),
                )


def _bridge_without_queue(conn: Connection) -> None:
    """Version 8 to 9: the Bridge resends from the CLI's record, so the Host keeps no event
    log or offered text, and a binding has no generation. The Bridge reports status again."""
    for table in ("host_bridge_event", "host_bridge_inbox_offer", "host_bridge_status"):
        _ = conn.execute(f"DROP TABLE {table}")
    _ = conn.execute(_BRIDGE_STATUS_DDL)
    _ = conn.execute("ALTER TABLE host_client_inbox_ack RENAME TO host_client_inbox_ack_7")
    _ = conn.execute(_CLIENT_INBOX_ACK_DDL)
    _ = conn.execute(
        "INSERT INTO host_client_inbox_ack SELECT inbox_id, binding_id, operation_id, provider, "
        "native_key FROM host_client_inbox_ack_7"
    )
    _ = conn.execute("DROP TABLE host_client_inbox_ack_7")
    _key_record_items_by_offset(conn)


_OPEN_TURN_STOP_COLUMNS: Final[tuple[str, ...]] = (
    "inbox_ids TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(inbox_ids))",
    "stop_cause TEXT CHECK (stop_cause IN ('restart', 'deploy', 'crash', 'session'))",
    "stopped_at TEXT CHECK ((stopped_at IS NULL) = (stop_cause IS NULL))",
)


_OPEN_TURN_STOP_DDL: Final[str] = "".join(
    f"ALTER TABLE host_open_turn ADD COLUMN {column};\n" for column in _OPEN_TURN_STOP_COLUMNS
)


def _open_turn_names_its_inputs(conn: Connection) -> None:
    """Version 9 to 10: the turn in progress names its inputs and what stopped it, so a Host
    that ends without a clean stop still tells the Agent."""
    for column in _OPEN_TURN_STOP_COLUMNS:
        _ = conn.execute(f"ALTER TABLE host_open_turn ADD COLUMN {column}")


_HARNESS_PROCESS_DDL: Final[str] = """
CREATE TABLE host_harness_process (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    pid INTEGER NOT NULL CHECK (pid > 1),
    pgid INTEGER NOT NULL CHECK (pgid > 1),
    started_at REAL NOT NULL CHECK (started_at > 0)
) STRICT
"""


def _any_harness_process(conn: Connection) -> None:
    """Version 10 to 11: the record also holds a harness process that shares its Host's group."""
    _ = conn.execute("ALTER TABLE host_harness_process RENAME TO host_harness_process_10")
    _ = conn.execute(_HARNESS_PROCESS_DDL)
    _ = conn.execute("INSERT INTO host_harness_process SELECT * FROM host_harness_process_10")
    _ = conn.execute("DROP TABLE host_harness_process_10")


_STOPPED_INPUT_DDL: Final[str] = """
CREATE TABLE host_stopped_input (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id)
) STRICT
"""


def _stopped_inputs_are_kept(conn: Connection) -> None:
    """Version 11 to 12: the inputs of a turn the user stopped are recorded, so that none of them
    is offered again when the turn left no record."""
    _ = conn.execute(_STOPPED_INPUT_DDL)


def _no_placement_copy(conn: Connection) -> None:
    """`host.db`'s registry alone says which Agents a host has and who runs each."""
    for table in ("host_authority", "host_bridge_home", "host_record_free_client"):
        _ = conn.execute(f"DROP TABLE {table}")


# What the timeline does not show yet: a settled turn, whose rows come from its record again, or a
# single item, which has no other record and is kept here whole.
_TIMELINE_BACKLOG_DDL: Final[str] = """
CREATE TABLE host_timeline_backlog (
    id INTEGER PRIMARY KEY,
    turn_key TEXT UNIQUE REFERENCES host_projected_turns (turn_key),
    item_id TEXT UNIQUE,
    item_json TEXT CHECK (json_valid(item_json)),
    reason TEXT NOT NULL,
    CHECK ((turn_key IS NULL) = (item_id IS NOT NULL)),
    CHECK ((item_id IS NULL) = (item_json IS NULL))
) STRICT
"""


def _timeline_backlog(conn: Connection) -> None:
    """Version 13 to 14: what the timeline could not show is kept until it can."""
    _ = conn.execute(_TIMELINE_BACKLOG_DDL)


_DDL: Final[str] = f"""
{HOST_INBOX_DDL}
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

{_STOPPED_INPUT_DDL};

{_TIMELINE_BACKLOG_DDL};

{_HARNESS_PROCESS_DDL};

{";".join(_OPEN_TURN_DDL)};
{_OPEN_TURN_STOP_DDL}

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

{_CLIENT_INBOX_ACK_DDL};

{_BRIDGE_STATUS_DDL};

{SCHEDULES_DDL}

"""

AGENT_DB: Final[SqliteSchema] = SqliteSchema(
    version=AGENT_DB_VERSION,
    ddl=_DDL,
    migrations=(
        (5, 6, _one_turn_record),
        (6, 7, _gaps_only_in_the_timeline),
        (7, 8, migrate_agent_inbox),
        (8, 9, _bridge_without_queue),
        (9, 10, _open_turn_names_its_inputs),
        (10, 11, _any_harness_process),
        (11, _BEFORE_ONE_RECORD, _stopped_inputs_are_kept),
        (_BEFORE_ONE_RECORD, _BEFORE_THE_BACKLOG, _no_placement_copy),
        (_BEFORE_THE_BACKLOG, AGENT_DB_VERSION, _timeline_backlog),
    ),
)
