"""Windowed counts over the canonical turn projection and unresolved record gaps."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from sqlite3 import Connection
from uuid import UUID

from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import read_open_turn


@dataclass(slots=True)
class TurnActivity:
    agents: set[UUID] = field(default_factory=set[UUID])
    started: int = 0
    completed: int = 0
    failed: int = 0
    reconciliation_required: int = 0


def _bucket(
    buckets: dict[datetime, TurnActivity],
    agent: UUID,
    raw: str | None,
    since: datetime,
    until: datetime,
) -> TurnActivity | None:
    if raw is None:
        return None
    at = datetime.fromisoformat(raw)
    if not since <= at < until:
        return None
    hour = at.replace(minute=0, second=0, microsecond=0)
    bucket = buckets.setdefault(hour, TurnActivity())
    bucket.agents.add(agent)
    return bucket


def accumulate_turn_activity(
    conn: Connection,
    agent: UUID,
    since: datetime,
    until: datetime,
    buckets: dict[datetime, TurnActivity],
) -> None:
    # Compare whole-second prefixes in SQL because projection timestamps omit a zero fraction.
    # The final comparison uses the exact half-open window.
    lower = since.isoformat(timespec="seconds")[:19]
    upper = (until + timedelta(seconds=1)).isoformat(timespec="seconds")[:19]
    rows = object_sequence(
        conn.execute(
            """
        SELECT status, started_at, ended_at FROM host_projected_turns
        WHERE (started_at >= ? AND started_at < ?) OR (ended_at >= ? AND ended_at < ?)
        """,
            (lower, upper, lower, upper),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as raw_status, (str() | None) as start, (str() | None) as end):
                status = ProjectedTurnStatus(raw_status)
            case _:
                raise ValueError("Invalid projected turn activity row")
        if (bucket := _bucket(buckets, agent, start, since, until)) is not None:
            bucket.started += 1
        if (bucket := _bucket(buckets, agent, end or start, since, until)) is not None:
            bucket.completed += status is ProjectedTurnStatus.COMPLETED
            bucket.failed += status is ProjectedTurnStatus.FAILED
    open_turn = read_open_turn(conn)
    if (
        open_turn is not None
        and (bucket := _bucket(buckets, agent, open_turn.started_at, since, until)) is not None
    ):
        bucket.started += 1
    rows = object_sequence(
        conn.execute(
            """
        SELECT MIN(observed_at) FROM host_projection_gaps
        GROUP BY harness, session_id, source_ref
        HAVING MIN(observed_at) >= ? AND MIN(observed_at) < ?
        """,
            (lower, upper),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as observed,):
                if (bucket := _bucket(buckets, agent, observed, since, until)) is not None:
                    bucket.reconciliation_required += 1
            case _:
                raise ValueError("Invalid projection gap activity row")
