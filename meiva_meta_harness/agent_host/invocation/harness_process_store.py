"""The per-agent process identity needed to reap an Antigravity ACP session after host exit."""

from sqlite3 import Connection

from base.host.boundary.untyped import object_of
from meiva_meta_harness.host.env.harness.owned_session import OwnedSession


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
