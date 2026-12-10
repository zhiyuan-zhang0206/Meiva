from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection
from psycopg.rows import TupleRow, class_row
from pydantic import BaseModel, ConfigDict

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import (
    FAULTS,
    IndexedEvent,
    SealBatch,
    SealEvent,
    TurnAnchor,
    UntimedRecoveredEvent,
    turn_boundary_key,
)
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.db.protocols import AsyncConnectionLike
from base.db.rows import aquery_one


class DanglingTurn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: int
    epoch: int
    context_id: UUID
    turn_id: UUID
    opened_seq: int
    last_event_seq: int
    last_event_ended_at: datetime | None
    planned_ended_at: datetime | None

    def end_event(self) -> SealEvent:
        if self.last_event_ended_at is not None:
            return turn_event(
                self.agent_id,
                self.epoch,
                self.context_id,
                self.turn_id,
                boundary="ended",
                at=self.last_event_ended_at,
            )
        kind = RuntimeEventKind.TURN_ENDED
        key = turn_boundary_key(self.agent_id, self.context_id, self.turn_id, "ended")
        return UntimedRecoveredEvent(
            epoch=self.epoch,
            context_id=self.context_id,
            turn_id=self.turn_id,
            kind=kind,
            source_key=key,
            semantic_digest=sha256(key.encode()).hexdigest(),
            visible=True,
            provenance=RuntimeProvenance.HOST,
        )


async def repair_turn_boundaries(
    conn: AsyncConnection[TupleRow], agent_id: int, *, exclude: UUID | None = None
) -> int | None:
    turns = await dangling_turns(conn, agent_id=agent_id, include_running=True)
    if not turns or turns[0].turn_id == exclude:
        return None
    turn = turns[0]
    return await append_runtime_batch_locked(
        conn,
        agent_id,
        SealBatch(epoch=turn.epoch, context_id=turn.context_id, events=(turn.end_event(),)),
    )


async def dangling_turns(
    conn: AsyncConnectionLike,
    *,
    agent_id: int | None = None,
    include_running: bool = False,
    machine: str | None = None,
) -> list[DanglingTurn]:
    status_filter = "" if include_running else "AND a.status <> 'running'"
    agent_filter = "" if agent_id is None else "AND s.agent_id = %s"
    machine_filter = "" if machine is None else "AND a.machine = %s"
    params = tuple(value for value in (agent_id, machine) if value is not None)
    async with conn.cursor(row_factory=class_row(DanglingTurn)) as cur:
        _ = await cur.execute(
            f"""
        SELECT s.agent_id, opened.epoch, opened.context_id, opened.turn_id, opened.seq AS opened_seq,
               last_event.seq AS last_event_seq, last_event.ended_at AS last_event_ended_at,
               last_event.ended_at AS planned_ended_at
        FROM agent_runtime_streams s
        JOIN agents_meta a ON a.id = s.agent_id
        CROSS JOIN LATERAL (
            SELECT e.epoch, e.context_id, e.turn_id, e.seq FROM agent_runtime_events e
            WHERE e.agent_id = s.agent_id AND e.context_id = s.context_id AND e.epoch = s.epoch
              AND e.kind = 'turn_opened' AND e.turn_id IS NOT NULL
            ORDER BY e.seq DESC LIMIT 1
        ) opened
        CROSS JOIN LATERAL (
            SELECT e.seq, (to_jsonb(e)->>'ended_at')::timestamptz AS ended_at
            FROM agent_runtime_events e
            WHERE e.agent_id = s.agent_id AND e.context_id = opened.context_id
              AND e.epoch = opened.epoch
              AND e.turn_id = opened.turn_id AND e.seq >= opened.seq
            ORDER BY ended_at DESC NULLS LAST, e.seq DESC LIMIT 1
        ) last_event
        WHERE s.active {status_filter} {agent_filter} {machine_filter}
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_events closed
            WHERE closed.agent_id = s.agent_id AND closed.context_id = opened.context_id
              AND closed.epoch = opened.epoch AND closed.turn_id = opened.turn_id
              AND closed.kind = 'turn_ended' AND closed.seq > opened.seq
          )
        ORDER BY s.agent_id, opened.seq
        """,  # noqa: S608
            params,
        )
        return await cur.fetchall()


def turn_event(
    agent: int,
    epoch: int,
    context: UUID,
    turn: UUID,
    *,
    boundary: Literal["opened", "ended"],
    at: datetime,
    anchor: TurnAnchor | None = None,
) -> IndexedEvent:
    kind = RuntimeEventKind(f"turn_{boundary}")
    key = turn_boundary_key(agent, context, turn, boundary)
    return IndexedEvent(
        epoch=epoch,
        context_id=context,
        turn_id=turn,
        kind=kind,
        source_key=key,
        semantic_digest=sha256(key.encode()).hexdigest(),
        visible=True,
        provenance=RuntimeProvenance.HOST,
        started_at=at,
        ended_at=at,
        turn_anchor=anchor,
    )


def execution_fault_event(
    agent: int, epoch: int, context: UUID, turn: UUID, *, at: datetime
) -> IndexedEvent:
    key = source_key(agent, str(context), str(turn), RuntimeEventKind.FAULT.value)
    return IndexedEvent(
        epoch=epoch,
        context_id=context,
        turn_id=turn,
        kind=RuntimeEventKind.FAULT,
        source_key=key,
        semantic_digest=sha256(key.encode()).hexdigest(),
        visible=True,
        provenance=RuntimeProvenance.HOST,
        started_at=at,
        ended_at=at,
        fact_code=FAULTS.index("execution"),
    )


class _FailureTarget(BaseModel):
    context_id: UUID
    turn_id: UUID | None


async def append_execution_fault_locked(
    conn: AsyncConnection[TupleRow],
    agent: int,
    epoch: int,
    *,
    admitted_at: datetime,
    failed_at: datetime,
) -> int | None:
    target = await aquery_one(
        conn,
        _FailureTarget,
        """
        SELECT s.context_id, opened.turn_id
        FROM agent_runtime_streams s
        LEFT JOIN LATERAL (
            SELECT e.turn_id FROM agent_runtime_events e
            WHERE e.agent_id=s.agent_id AND e.epoch=s.epoch AND e.context_id=s.context_id
              AND e.kind='turn_opened' AND e.turn_id IS NOT NULL
              AND e.started_at>=date_trunc('milliseconds', %s::timestamptz)
            ORDER BY e.seq DESC LIMIT 1
        ) opened ON true
        WHERE s.agent_id=%s AND s.epoch=%s AND s.active
        """,
        (admitted_at, agent, epoch),
    )
    if target is None:
        return None
    context = target.context_id
    turn = target.turn_id or uuid5(NAMESPACE_URL, f"meiva:failed:{agent}:{admitted_at.isoformat()}")
    fault = execution_fault_event(agent, epoch, context, turn, at=failed_at)
    events = (
        (turn_event(agent, epoch, context, turn, boundary="ended", at=failed_at), fault)
        if target.turn_id is not None
        else (fault,)
    )
    return await append_runtime_batch_locked(
        conn, agent, SealBatch(epoch=epoch, context_id=context, events=events)
    )
