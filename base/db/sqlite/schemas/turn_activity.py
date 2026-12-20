"""The user-send evidence kept in the Host's turn-activity.sqlite3."""

from base.db.sqlite.schema import SqliteSchema

USER_SENDS_DB = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE user_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id INTEGER NOT NULL,
    sent_at TEXT NOT NULL
) STRICT;
CREATE INDEX user_sends_window ON user_sends(sent_at);
""",
)
