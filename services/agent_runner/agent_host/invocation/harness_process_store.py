"""The per-agent process identity needed to reap an Antigravity ACP session after host exit."""

from sqlite3 import Connection

from base.host.boundary.untyped import object_of
from base.host.env.harness.owned_session import OwnedSession


def install_harness_process_schema(conn: Connection) -> None:
    _ = conn.execute(
        """
        CREATE TABLE IF NOT EXISTS host_harness_process (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            pid INTEGER NOT NULL CHECK (pid > 1),
            pgid INTEGER NOT NULL CHECK (pgid = pid),
            started_at REAL NOT NULL CHECK (started_at > 0)
        ) STRICT
        """
    )


def read_harness_process(conn: Connection) -> OwnedSession | None:
    match object_of(
        conn.execute("SELECT pid, pgid, started_at FROM host_harness_process").fetchone
    ):
        case None:
            return None
        case (int() as pid, int() as pgid, float() as started_at):
            return OwnedSession(pid, pgid, started_at)
        case _:
            raise ValueError("Invalid harness process record")
