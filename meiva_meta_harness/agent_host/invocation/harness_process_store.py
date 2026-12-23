"""The per-agent identity of the harness process, needed to stop it after its Host is gone."""

from sqlite3 import Connection

from base.host.boundary.untyped import object_of
from base.host.env.harness.owned_tree import OwnedTree


def read_harness_process(conn: Connection) -> OwnedTree | None:
    match object_of(
        conn.execute("SELECT pid, pgid, started_at FROM host_harness_process").fetchone
    ):
        case None:
            return None
        case (int() as pid, int() as pgid, float() as started_at):
            return OwnedTree(pid, pgid, started_at)
        case _:
            raise ValueError("Invalid harness process record")
