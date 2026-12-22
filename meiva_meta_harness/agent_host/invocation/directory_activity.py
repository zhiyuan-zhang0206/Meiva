"""Last durable activity of an agent on this host, read from its turn record."""

from datetime import datetime
from sqlite3 import Connection

from base.host.boundary.untyped import object_of


def read_last_activity(conn: Connection) -> datetime | None:
    """The newest time on a closed turn or on the turn in progress."""
    found = conn.execute(
        "SELECT max(at) FROM ("
        "SELECT MAX(COALESCE(ended_at, started_at)) AS at FROM host_projected_turns "
        "UNION ALL SELECT active_at FROM host_open_turn)"
    )
    match object_of(found.fetchone):
        case (None,):
            return None
        case (str() as timestamp,):
            parsed = datetime.fromisoformat(timestamp)
            if parsed.utcoffset() is not None:
                return parsed
        case _:
            pass
    raise ValueError("turn record timestamp is malformed")
