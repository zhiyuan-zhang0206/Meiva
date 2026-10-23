"""Compaction live-run events — the SSE started/terminal pair.

Extracted from `agent/graph/hooks/compact.py` (file line budget; an earlier task). Emits
the pair consumed by the frontend's ticking "Compacting" block: `compact_started`
when a forced/auto compaction begins, and exactly one `compact_finished`
(success / failure / replaced) when it ends. The wire contract lives in
`base/events/live/projection.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from base.events.live.projection import (
    CompactFinished,
    CompactionMode,
    CompactionStatus,
    CompactStarted,
)
from base.events.live.publisher import AgentEventPublisher


# meiva:note
# The wire payload of a run's start, from values: the run id and the start time come from the caller.
def compact_started_event(
    agent_id: int, *, compact_id: str, started_at: datetime, mode: CompactionMode
) -> str:
    return CompactStarted(
        agent_id=agent_id, compact_id=compact_id, started_at=started_at.isoformat(), mode=mode
    ).model_dump_json()


# meiva:note
# The wire payload of a run's end, None when the start emitted no run id (nothing to close).
def compact_finished_event(
    agent_id: int, compact_id: str | None, *, finished_at: datetime, status: CompactionStatus
) -> str | None:
    if compact_id is None:
        return None
    return CompactFinished(
        agent_id=agent_id,
        compact_id=compact_id,
        status=status,
        finished_at=finished_at.isoformat(),
    ).model_dump_json()


def emit_compact_started(
    publisher: AgentEventPublisher | None,
    agent_id: int,
    *,
    mode: CompactionMode,
) -> str | None:
    """Emit the start of one forced/auto compaction run; returns its
    ``compact_id`` — the pairing key for the terminal `emit_compact_finished`.

    No publisher (container / eval contexts) returns None: callers then carry
    None as the run id and the matching finish is silently skipped — the live
    view is best-effort by design, the durable summary marker is not.
    """
    if publisher is None:
        return None
    compact_id = uuid4().hex
    publisher.emit(
        compact_started_event(
            agent_id, compact_id=compact_id, started_at=datetime.now(UTC), mode=mode
        )
    )
    return compact_id


def emit_compact_finished(
    publisher: AgentEventPublisher | None,
    agent_id: int,
    compact_id: str | None,
    *,
    status: CompactionStatus,
) -> None:
    """Emit the terminal signal of one compaction run, closing its ticking
    "Compacting" block.

    Every emitted `CompactStarted` reaches exactly one of these: success (the
    summary was generated and applied), failure (every attempt failed), or
    replaced (the outcome was discarded — superseded by a later compact in the
    same batch, or dropped by a co-batched cancel). No publisher / no run id
    is a no-op (see `emit_compact_started`).
    """
    if publisher is None:
        return
    event = compact_finished_event(
        agent_id, compact_id, finished_at=datetime.now(UTC), status=status
    )
    if event is not None:
        publisher.emit(event)
