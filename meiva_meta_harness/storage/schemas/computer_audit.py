"""Target schema for the computer audit SQLite database."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

COMPUTER_AUDIT_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE computer_audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    agent_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX idx_computer_audit_events_type_ts
    ON computer_audit_events (event_type, ts);

CREATE INDEX idx_computer_audit_events_agent_ts
    ON computer_audit_events (agent_id, ts);
""",
)
