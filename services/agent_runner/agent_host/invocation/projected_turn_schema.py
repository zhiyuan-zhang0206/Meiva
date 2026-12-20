"""Target schema for the durable projected-turn store."""

from sqlite3 import Connection

from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_projected_turns (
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
) STRICT
"""
_SCHEMA_STATEMENTS = (
    _SCHEMA,
    """CREATE TABLE IF NOT EXISTS host_projected_turn_inputs (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id),
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    UNIQUE (turn_key, ordinal)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS host_projected_work_steps (
    turn_key TEXT NOT NULL REFERENCES host_projected_turns (turn_key),
    item_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    ordinal INTEGER,
    UNIQUE (turn_key, item_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS host_projection_gaps (
    gap_key TEXT PRIMARY KEY CHECK (length(gap_key) = 64),
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL CHECK (length(source_ref) > 0),
    detail TEXT NOT NULL CHECK (length(detail) > 0),
    observed_at TEXT NOT NULL
) STRICT""",
)


def ensure_projection_schema(conn: Connection) -> None:
    ensure_publication_schema(conn)
    for statement in _SCHEMA_STATEMENTS:
        _ = conn.execute(statement)
