"""Target schemas of the Meiva Harness databases: the record, and the journal of model calls."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

MEIVA_HARNESS_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE meiva_harness_checkpoints (
    thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT, type TEXT, checkpoint TEXT NOT NULL, metadata TEXT NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE meiva_harness_checkpoint_blobs (
    thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, channel TEXT NOT NULL,
    version TEXT NOT NULL, type TEXT NOT NULL, blob BLOB,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
) STRICT, WITHOUT ROWID;

CREATE TABLE meiva_harness_checkpoint_writes (
    thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL, task_path TEXT NOT NULL, idx INTEGER NOT NULL,
    channel TEXT NOT NULL, type TEXT, blob BLOB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
) STRICT, WITHOUT ROWID;

CREATE TABLE consumed_inputs (
    input_uuid TEXT PRIMARY KEY,
    inbox_id INTEGER NOT NULL CHECK (inbox_id > 0),
    input_key TEXT NOT NULL UNIQUE,
    claimed_at TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    consumed_at TEXT NOT NULL
) STRICT;
""",
)

CALL_JOURNAL_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE model_calls (
    call_id TEXT PRIMARY KEY,
    input_key TEXT,
    call TEXT NOT NULL CHECK (json_valid(call))
) STRICT;

CREATE INDEX idx_model_calls_input_key ON model_calls (input_key);
""",
)
