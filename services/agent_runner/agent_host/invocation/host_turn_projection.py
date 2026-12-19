"""Projected-turn identity read API (step 9, part 2a).

The cache and its writer/reader API live in `settlement.projection_store`; callers import the
store directly. This module resolves an inbox id to a projected turn and asks a record reader for
the reply, work and input timestamp behind that turn's identity. Nothing here switches the live
`host_turns` readers or writers; that cutover is S9.2b.
"""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Connection
from typing import Protocol

from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurn,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)

__all__ = [
    "ProjectedTurnEvidence",
    "ProjectedTurnQuery",
    "read_projected_input_timestamp",
    "read_projected_query",
    "read_projected_reply",
    "read_projected_work",
]


@dataclass(frozen=True, slots=True)
class ProjectedTurnQuery:
    turn: ProjectedTurn
    inbox_id: int
    inbox_operation_id: str
    inputs: tuple[tuple[int, str], ...]


class ProjectedTurnEvidence(Protocol):
    """Reads the reply, work and input timestamp behind a projected turn's identity."""

    def read_reply(self, query: ProjectedTurnQuery) -> str | None: ...

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None: ...

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None: ...


def read_projected_query(conn: Connection, inbox_id: int) -> ProjectedTurnQuery | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    turn = read_projected_turn_for_inbox(conn, inbox_id)
    if turn is None:
        return None
    rows = object_sequence(
        conn.execute(
            """
            SELECT i.inbox_id, inbox.inbox_operation_id
            FROM host_projected_turn_inputs AS i
            JOIN host_inbox AS inbox ON inbox.id = i.inbox_id
            WHERE i.turn_key = ?
            ORDER BY i.ordinal, i.inbox_id
            """,
            (turn.turn_key,),
        ).fetchall()
    )
    inputs: list[tuple[int, str]] = []
    for row in rows:
        match row:
            case (int() as input_inbox_id, str() as operation_id):
                inputs.append((input_inbox_id, operation_id))
            case _:
                raise ValueError("Malformed projected turn input row")
    current = next((op for input_id, op in inputs if input_id == inbox_id), None)
    if current is None:
        raise ValueError("Projected turn does not map its requested inbox input")
    return ProjectedTurnQuery(turn, inbox_id, current, tuple(inputs))


def read_projected_reply(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> str | None:
    query = read_projected_query(conn, inbox_id)
    if (
        query is None
        or query.turn.status is not ProjectedTurnStatus.COMPLETED
        or query.turn.publication_id is None
    ):
        return None
    try:
        return evidence.read_reply(query)
    except (OSError, RuntimeError, ValueError):
        return None


def read_projected_work(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    query = read_projected_query(conn, inbox_id)
    if query is None or query.turn.status is not ProjectedTurnStatus.COMPLETED:
        return None
    try:
        return evidence.read_work(query)
    except (OSError, RuntimeError, ValueError):
        return None


def read_projected_input_timestamp(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> str | None:
    query = read_projected_query(conn, inbox_id)
    if query is None:
        return None
    try:
        return evidence.read_input_timestamp(query)
    except (OSError, RuntimeError, ValueError):
        return None
