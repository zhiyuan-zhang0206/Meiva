"""Last durable activity of an agent on this host."""

from datetime import UTC, datetime
from sqlite3 import Connection

from base.host.boundary.untyped import object_of


def record_directory_activity(conn: Connection, happened_at: datetime) -> None:
    if not conn.in_transaction or happened_at.utcoffset() is None:
        raise ValueError("directory activity requires a committed turn transaction and aware clock")
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_directory_activity (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision INTEGER NOT NULL CHECK (revision > 0),
            last_active_at TEXT NOT NULL
        ) STRICT
        """)
    _ = conn.execute(
        """
        INSERT INTO host_directory_activity (singleton, revision, last_active_at) VALUES (1, 1, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            revision = revision + 1, last_active_at = max(last_active_at, excluded.last_active_at)
        """,
        (happened_at.astimezone(UTC).isoformat(timespec="microseconds"),),
    )


def read_directory_activity(conn: Connection) -> tuple[int, datetime] | None:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_directory_activity'"
    )
    if table.fetchone() is None:
        return None
    found = conn.execute("SELECT revision, last_active_at FROM host_directory_activity")
    match object_of(found.fetchall):
        case [(int() as revision, str() as timestamp)] if revision > 0:
            parsed = datetime.fromisoformat(timestamp)
            if parsed.utcoffset() is not None:
                return revision, parsed
        case _:
            pass
    raise ValueError("directory activity projection is malformed")
