"""The turn in progress: the open part of an Agent's turn record.

`host_open_turn` holds at most one row. Both writers of turns fill it: the managed delivery
lane while its harness runs a turn, and the Bridge replay for an attached session. Writing the
closed turn to `host_projected_turns` removes the row. A row never says that an Agent is
running; that comes from the harness lane or the Bridge status.

The managed lane also names the inputs the turn took. When the Host stops the turn, the row is
marked with the cause and stays until `settle_stop` has told the Agent, in this Host or the next. It
then also names the inputs of the turns that the harness starts before its session is closed.
A row that a new Host finds without a mark belongs to a Host that ended without a clean stop.
"""

import json
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import StrEnum
from sqlite3 import Connection
from uuid import UUID

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedHarness, ProviderTurn


class StopCause(StrEnum):
    RESTART = "restart"
    DEPLOY = "deploy"
    CRASH = "crash"
    # The Host closed the harness session, or the harness ended by itself, while the Host ran on.
    SESSION = "session"


@dataclass(frozen=True, slots=True)
class TurnStop:
    cause: StopCause
    at: str


@dataclass(frozen=True, slots=True)
class OpenTurn:
    harness: ProjectedHarness
    session_id: str | None
    provider_turn_id: str
    started_at: str | None
    active_at: str | None
    inbox_ids: tuple[int, ...] = ()
    stop: TurnStop | None = None

    @property
    def provider_turn(self) -> ProviderTurn:
        return ProviderTurn(self.session_id, self.provider_turn_id)


def projected_harness(value: str) -> ProjectedHarness:
    match value:
        case "meiva" | "claude_code" | "codex" | "antigravity":
            return value
        case _:
            raise ValueError(f"Unknown turn harness {value!r}")


def _inbox_ids(encoded: str) -> tuple[int, ...]:
    decoded = object_of(json.loads, encoded)
    if not is_object_list(decoded):
        raise ValueError("Malformed open turn inputs")
    ids = tuple(item for item in decoded if isinstance(item, int))
    if len(ids) != len(decoded):
        raise ValueError("Malformed open turn inputs")
    return ids


def read_open_turn(conn: Connection) -> OpenTurn | None:
    row = object_of(
        conn.execute(
            "SELECT harness, session_id, provider_turn_id, started_at, active_at, inbox_ids, "
            "stop_cause, stopped_at FROM host_open_turn"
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
            str() as inbox_ids,
            (str() | None) as cause,
            (str() | None) as stopped_at,
        ):
            return OpenTurn(
                projected_harness(harness),
                session_id,
                provider_turn_id,
                started_at,
                active_at,
                _inbox_ids(inbox_ids),
                None
                if cause is None or stopped_at is None
                else TurnStop(StopCause(cause), stopped_at),
            )
        case _:
            raise ValueError("Malformed open turn row")


def record_open_turn(conn: Connection, turn: OpenTurn) -> None:
    """Open `turn`, or widen the time span of the same turn that is already open.

    Times are normalized UTC ISO-8601 strings, which order as text. A stopped turn keeps the row.
    The same stop cuts short a turn that the harness starts meanwhile, so the row takes its inputs,
    or is marked from the start when no turn was open.
    """
    if not conn.in_transaction:
        raise ValueError("An open turn requires the current transaction")
    current = read_open_turn(conn)
    if current is not None and current.stop is not None:
        inputs = sorted({*current.inbox_ids, *turn.inbox_ids})
        _ = conn.execute("UPDATE host_open_turn SET inbox_ids = ?", (json.dumps(inputs),))
        return
    started, active = turn.started_at, turn.active_at
    if current is not None and current.provider_turn == turn.provider_turn:
        started = min(filter(None, (current.started_at, started)), default=None)
        active = max(filter(None, (current.active_at, active)), default=None)
    _ = conn.execute(
        """
        INSERT INTO host_open_turn
            (singleton, harness, session_id, provider_turn_id, started_at, active_at, inbox_ids,
             stop_cause, stopped_at)
        VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (singleton) DO UPDATE SET
            harness = excluded.harness, session_id = excluded.session_id,
            provider_turn_id = excluded.provider_turn_id,
            started_at = excluded.started_at, active_at = excluded.active_at,
            inbox_ids = excluded.inbox_ids,
            stop_cause = excluded.stop_cause, stopped_at = excluded.stopped_at
        """,
        (
            turn.harness,
            turn.session_id,
            turn.provider_turn_id,
            started,
            active,
            json.dumps(turn.inbox_ids),
            None if turn.stop is None else turn.stop.cause.value,
            None if turn.stop is None else turn.stop.at,
        ),
    )


def stop_open_turn(conn: Connection, stop: TurnStop) -> None:
    """Something is ending the turn in progress. The first cause stands."""
    _ = conn.execute(
        "UPDATE host_open_turn SET stop_cause = ?, stopped_at = ? WHERE stop_cause IS NULL",
        (stop.cause.value, stop.at),
    )


def cancel_open_turn(conn: Connection, provider_turn_id: str, inputs: Collection[int]) -> bool:
    """The user stopped `provider_turn_id`, so its `inputs` are not resumed, also when the Host is
    already ending the session for its own cause. False when no row names the turn or an input of it
    any more: it ended, or the Agent has been told to resume it."""
    turn = read_open_turn(conn)
    if turn is None:
        return False
    if turn.provider_turn_id != provider_turn_id and not set(inputs) & set(turn.inbox_ids):
        return False
    left = [inbox_id for inbox_id in turn.inbox_ids if inbox_id not in inputs]
    _ = conn.execute("UPDATE host_open_turn SET inbox_ids = ?", (json.dumps(left),))
    return True


def drop_stopped_turn(conn: Connection) -> None:
    _ = conn.execute("DELETE FROM host_open_turn WHERE stop_cause IS NOT NULL")


def close_open_turn(conn: Connection, turn: ProviderTurn) -> None:
    """`turn` is over, so it is no longer the open one. A stopped turn waits for `settle_stop`.

    Its closed record says so, and for a managed harness also its lane: the record may name the turn
    differently than the event stream, and it can be read before the turn opens. No time tells it,
    because the next turn can open before that record is read.
    """
    _ = conn.execute(
        "DELETE FROM host_open_turn "
        "WHERE stop_cause IS NULL AND session_id IS ? AND provider_turn_id = ?",
        (turn.session_id, turn.provider_turn_id),
    )


class SeenTurnStarts:
    """Since when this Host has seen an attached session at work, for a turn not yet recorded.

    A Bridge may record a turn only with its first reply, and a message sent before that still
    waits behind the turn. The recorded start replaces the seen one once there is one.
    """

    def __init__(self) -> None:
        self._seen: dict[UUID, str] = {}

    def start(
        self, agent: UUID, *, running: bool, recorded: str | None, now: Callable[[], str]
    ) -> str | None:
        if not running:
            _ = self._seen.pop(agent, None)
            return None
        seen = self._seen.get(agent)
        if seen is None:
            seen = self._seen[agent] = now()
        return recorded or seen
