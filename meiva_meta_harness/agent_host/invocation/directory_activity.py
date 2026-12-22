"""Last durable activity of an agent on this host."""

from datetime import UTC, datetime
from sqlite3 import Connection

from base.host.boundary.untyped import object_of


def record_directory_activity(conn: Connection, happened_at: datetime) -> None:
    if not conn.in_transaction or happened_at.utcoffset() is None:
        raise ValueError("directory activity requires a committed turn transaction and aware clock")
    _ = conn.execute(
        """
        INSERT INTO host_directory_activity (singleton, revision, last_active_at) VALUES (1, 1, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            revision = revision + 1, last_active_at = max(last_active_at, excluded.last_active_at)
        """,
        (happened_at.astimezone(UTC).isoformat(timespec="microseconds"),),
    )


def read_last_activity(conn: Connection) -> datetime | None:
    """The newer of the last settled turn and the newest timeline item. An Agent in an attached
    session settles no turn here and has only the latter."""
    settled = read_directory_activity(conn)
    # Newest by insertion: a backwards walk of the primary key that stops at the first timestamp.
    found = conn.execute(
        "SELECT created_at FROM timeline_items WHERE created_at IS NOT NULL "
        "ORDER BY seq DESC LIMIT 1"
    )
    moments = [] if settled is None else [settled[1]]
    match object_of(found.fetchone):
        case None:
            pass
        case (str() as timestamp,):
            parsed = datetime.fromisoformat(timestamp)
            # Timeline timestamps without an offset are UTC.
            moments.append(parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=UTC))
        case _:
            raise ValueError("timeline item timestamp is malformed")
    return max(moments, default=None)


def read_directory_activity(conn: Connection) -> tuple[int, datetime] | None:
    found = conn.execute("SELECT revision, last_active_at FROM host_directory_activity")
    match object_of(found.fetchall):
        case []:
            return None
        case [(int() as revision, str() as timestamp)] if revision > 0:
            parsed = datetime.fromisoformat(timestamp)
            if parsed.utcoffset() is not None:
                return revision, parsed
        case _:
            pass
    raise ValueError("directory activity projection is malformed")
