"""The turn in progress: the open part of an Agent's turn record.

`host_open_turn` holds at most one row. Both writers of turns fill it: the managed delivery
lane while its harness runs a turn, and the Bridge replay for an attached session. Writing the
closed turn to `host_projected_turns` removes the row. A row never says that an Agent is
running; that comes from the harness lane or the Bridge status.
"""

from dataclasses import dataclass
from sqlite3 import Connection

from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedHarness


@dataclass(frozen=True, slots=True)
class OpenTurn:
    harness: ProjectedHarness
    session_id: str | None
    provider_turn_id: str
    started_at: str | None
    active_at: str | None


def projected_harness(value: str) -> ProjectedHarness:
    match value:
        case "meiva" | "claude_code" | "codex" | "antigravity":
            return value
        case _:
            raise ValueError(f"Unknown turn harness {value!r}")


def read_open_turn(conn: Connection) -> OpenTurn | None:
    row = object_of(
        conn.execute(
            "SELECT harness, session_id, provider_turn_id, started_at, active_at "
            "FROM host_open_turn"
        ).fetchone
    )
    match row:
        case None:
            return None
        case (
            str() as harness,
            (str() | None) as session_id,
            str() as provider_turn_id,
            (str() | None) as started_at,
            (str() | None) as active_at,
        ):
            return OpenTurn(
                projected_harness(harness), session_id, provider_turn_id, started_at, active_at
            )
        case _:
            raise ValueError("Malformed open turn row")


def record_open_turn(conn: Connection, turn: OpenTurn) -> None:
    """Open `turn`, or widen the time span of the same turn that is already open.

    Times are normalized UTC ISO-8601 strings, which order as text.
    """
    if not conn.in_transaction:
        raise ValueError("An open turn requires the current transaction")
    current = read_open_turn(conn)
    started, active = turn.started_at, turn.active_at
    if current is not None and current.provider_turn_id == turn.provider_turn_id:
        started = min(filter(None, (current.started_at, started)), default=None)
        active = max(filter(None, (current.active_at, active)), default=None)
    _ = conn.execute(
        """
        INSERT INTO host_open_turn
            (singleton, harness, session_id, provider_turn_id, started_at, active_at)
        VALUES (1, ?, ?, ?, ?, ?) ON CONFLICT (singleton) DO UPDATE SET
            harness = excluded.harness, session_id = excluded.session_id,
            provider_turn_id = excluded.provider_turn_id,
            started_at = excluded.started_at, active_at = excluded.active_at
        """,
        (turn.harness, turn.session_id, turn.provider_turn_id, started, active),
    )


def clear_open_turn(conn: Connection, provider_turn_id: str) -> None:
    """The managed harness reported the end of `provider_turn_id`.

    Its record can be projected before the start event is read, so writing the closed turn
    alone does not remove the row.
    """
    _ = conn.execute("DELETE FROM host_open_turn WHERE provider_turn_id = ?", (provider_turn_id,))


def settle_open_turn(conn: Connection, provider_turn_id: str, ended_at: str | None) -> None:
    """A closed turn was written: drop the open row it covers.

    A managed harness may name a turn differently in its record than on its event stream, and
    its record is projected after the next turn can already have opened. The row goes when it
    names this turn or began before this turn ended.
    """
    _ = conn.execute(
        "DELETE FROM host_open_turn WHERE provider_turn_id = ? OR started_at <= ?",
        (provider_turn_id, ended_at),
    )
