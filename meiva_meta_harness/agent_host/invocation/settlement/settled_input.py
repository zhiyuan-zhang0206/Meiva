"""Which inputs are settled: no turn takes them again.

A closed turn settles the inputs it took. A turn the user stopped may leave no record that closes
it, so the stop settles its inputs itself.
"""

from collections.abc import Collection
from sqlite3 import Connection

from base.host.boundary.untyped import object_of

# Whether the `host_inbox` row of the surrounding query is settled.
INPUT_IS_SETTLED = (
    "(EXISTS (SELECT 1 FROM host_projected_turn_inputs WHERE inbox_id = host_inbox.id) "
    "OR EXISTS (SELECT 1 FROM host_stopped_input WHERE inbox_id = host_inbox.id))"
)


def settle_stopped_inputs(conn: Connection, inbox_ids: Collection[int]) -> None:
    """The user stopped the turn that took these inputs."""
    if not conn.in_transaction:
        raise ValueError("Stopped inputs require the current transaction")
    _ = conn.executemany(
        "INSERT INTO host_stopped_input (inbox_id) VALUES (?) ON CONFLICT DO NOTHING",
        [(inbox_id,) for inbox_id in inbox_ids],
    )


def is_settled(conn: Connection, inbox_id: int) -> bool:
    row = object_of(
        conn.execute(
            f"SELECT 1 FROM host_inbox WHERE id = ? AND {INPUT_IS_SETTLED}",  # noqa: S608
            (inbox_id,),
        ).fetchone
    )
    return row is not None
