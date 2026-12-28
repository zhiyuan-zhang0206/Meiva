"""Target schema for the browser sessions SQLite database."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

BROWSER_SESSIONS_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE browser_sessions (
    browser_origin TEXT NOT NULL,
    token_sha256 TEXT NOT NULL,
    bearer_digest TEXT NOT NULL,
    created_at_wall_s REAL NOT NULL,
    expires_at_wall_s REAL NOT NULL,
    idle_expires_at_wall_s REAL NOT NULL,
    PRIMARY KEY (browser_origin, token_sha256)
) STRICT;
""",
)
