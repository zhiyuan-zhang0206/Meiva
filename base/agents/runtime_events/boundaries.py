from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection, sql
from pydantic import BaseModel, ConfigDict

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import (
    IndexedEvent,
    SealEvent,
    TurnAnchor,
    UntimedRecoveredEvent,
)
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.db.rows import aquery_all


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
        key = source_key(self.agent_id, str(self.context_id), str(self.turn_id), kind.value)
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


async def dangling_turns[Row](
    conn: AsyncConnection[Row], *, agent_id: int | None = None, include_running: bool = False
) -> list[DanglingTurn]:
    return await aquery_all(
        conn,
        DanglingTurn,
        sql.SQL("""
        SELECT s.agent_id, s.epoch, s.context_id, opened.turn_id, opened.seq AS opened_seq,
               last_event.seq AS last_event_seq, last_event.ended_at AS last_event_ended_at,
               last_event.ended_at AS planned_ended_at
        FROM agent_runtime_streams s
        JOIN agents_meta a ON a.id = s.agent_id
        CROSS JOIN LATERAL (
            SELECT e.turn_id, e.seq FROM agent_runtime_events e
            WHERE e.agent_id = s.agent_id AND e.context_id = s.context_id AND e.epoch = s.epoch
              AND e.kind = 'turn_opened' AND e.turn_id IS NOT NULL
            ORDER BY e.seq DESC LIMIT 1
        ) opened
        CROSS JOIN LATERAL (
            SELECT e.seq, (to_jsonb(e)->>'ended_at')::timestamptz AS ended_at
            FROM agent_runtime_events e
            WHERE e.agent_id = s.agent_id AND e.context_id = s.context_id AND e.epoch = s.epoch
              AND e.turn_id = opened.turn_id AND e.seq >= opened.seq
            ORDER BY ended_at DESC NULLS LAST, e.seq DESC LIMIT 1
        ) last_event
        WHERE s.active {status_filter}
          AND (%s::bigint IS NULL OR s.agent_id = %s)
          AND NOT EXISTS (
            SELECT 1 FROM agent_runtime_events e
            WHERE e.agent_id = s.agent_id AND e.context_id = s.context_id AND e.epoch = s.epoch
              AND e.turn_id = opened.turn_id AND e.kind = 'turn_ended' AND e.seq > opened.seq
          )
        ORDER BY s.agent_id
        """).format(status_filter=sql.SQL("" if include_running else "AND a.status <> 'running'")),
        (agent_id, agent_id),
    )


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
    key = source_key(agent, str(context), str(turn), kind.value)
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
