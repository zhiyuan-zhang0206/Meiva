from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection

PICKUP_INPUT = "timeline-pickup-input:"
BEFORE_PICKUP = "timeline-before-pickup:"
_ORDERED_KINDS = ["reasoning", "reply", "tool_call", "tool_result", "system_return"]


@dataclass(frozen=True)
class RecordedPickupInput:
    pickup_key: bytes
    offset: int
    block: int


@dataclass(frozen=True)
class SealedRecordRow:
    source_key: bytes
    recorded_at: datetime | None
    observed_at: datetime | None


def fact_range(prefix: str) -> tuple[str, str]:
    return prefix, prefix[:-1] + ";"


# meiva:link base/agents/history/docs/timeline/timeline.md
async def remember_pickup_order(
    conn: AsyncConnection,
    agent_id: int,
    binding_id: UUID,
    recorded: Sequence[RecordedPickupInput],
    sealed: Sequence[SealedRecordRow],
    turn_openings: Sequence[bytes],
) -> None:
    first, last = fact_range(PICKUP_INPUT)
    params = {
        "agent": agent_id,
        "binding": binding_id,
        "first": first,
        "last": last,
        "input": PICKUP_INPUT,
        "before": BEFORE_PICKUP,
        "kinds": _ORDERED_KINDS,
    }
    if recorded:
        _ = await conn.execute(
            _RECORD_INPUTS,
            {
                **params,
                "pickup_keys": [item.pickup_key for item in recorded],
                "positions": [item.offset for item in recorded],
                "blocks": [item.block for item in recorded],
            },
        )
    if sealed:
        _ = await conn.execute(
            _ORDER_SEALED_ROWS,
            {
                **params,
                "keys": [row.source_key for row in sealed],
                "recorded": [row.recorded_at for row in sealed],
                "observed": [row.observed_at for row in sealed],
                "openings": list(turn_openings),
            },
        )


_RECORD_INPUTS = """
WITH inputs AS (
    INSERT INTO runtime_source_facts
        (binding_id, source_kind, fact_key, content_digest, source_offset)
    SELECT %(binding)s, 'record', concat(%(input)s::text, lpad(p.seq::text,19,'0'), ':', i.block),
           encode(p.semantic_digest, 'hex'), i.pos
    FROM unnest(%(pickup_keys)s::bytea[], %(positions)s::bigint[], %(blocks)s::bigint[])
        AS i(pickup_key, pos, block)
    JOIN agent_runtime_events p ON p.agent_id=%(agent)s AND p.source_key=i.pickup_key
    WHERE p.visible AND p.kind='input_ack' AND p.provenance='inbound' AND p.turn_id IS NULL
    ON CONFLICT DO NOTHING
    RETURNING split_part(fact_key, ':', 2)::bigint AS pickup_seq, source_offset AS pos,
              split_part(fact_key, ':', 3)::bigint AS block
)
INSERT INTO runtime_source_facts
    (binding_id, source_kind, fact_key, content_digest, source_offset)
SELECT r.binding_id, 'record',
       concat(%(before)s::text, lpad(r.seq::text,19,'0'), ':', lpad(p.seq::text,19,'0')),
       encode(r.anchor_digest, 'hex'), r.start_pos
FROM inputs i
JOIN agent_runtime_events p ON p.agent_id=%(agent)s AND p.seq=i.pickup_seq
JOIN agent_runtime_events r ON r.agent_id=p.agent_id AND r.seq>p.seq
    AND r.epoch=p.epoch AND r.context_id=p.context_id
WHERE r.binding_id=%(binding)s AND r.visible AND r.kind=ANY(%(kinds)s)
  AND r.provenance='provider' AND r.turn_id IS NOT NULL AND NOT r.record_body_unavailable
  AND (r.start_pos, r.block_pos) < (i.pos, i.block)
ON CONFLICT DO NOTHING
"""

_ORDER_SEALED_ROWS = """
WITH recorded AS MATERIALIZED (
    SELECT split_part(f.fact_key, ':', 2)::bigint AS pickup_seq,
           f.source_offset AS pos, split_part(f.fact_key, ':', 3)::bigint AS block
    FROM runtime_source_facts f
    WHERE f.binding_id=%(binding)s AND f.source_kind='record'
      AND f.fact_key >= %(first)s AND f.fact_key < %(last)s
),
sealed AS (
    SELECT r.seq, r.binding_id, r.epoch, r.context_id, r.start_pos, r.block_pos,
           r.anchor_digest, s.recorded_at, s.observed_at
    FROM unnest(%(keys)s::bytea[], %(recorded)s::timestamptz[], %(observed)s::timestamptz[])
        AS s(source_key, recorded_at, observed_at)
    JOIN agent_runtime_events r ON r.agent_id=%(agent)s AND r.source_key=s.source_key
    WHERE r.binding_id=%(binding)s AND r.visible AND r.kind=ANY(%(kinds)s)
      AND r.provenance='provider' AND r.turn_id IS NOT NULL AND NOT r.record_body_unavailable
),
opened AS MATERIALIZED (
    SELECT min(o.seq) AS seq FROM agent_runtime_events o
    WHERE o.agent_id=%(agent)s AND o.source_key=ANY(%(openings)s::bytea[])
),
pickups AS MATERIALIZED (
    SELECT p.seq, p.epoch, p.context_id, p.started_at, own.pos, own.block
    FROM agent_runtime_events p
    JOIN agent_runtime_streams s ON s.agent_id=p.agent_id
    LEFT JOIN recorded own ON own.pickup_seq=p.seq
    WHERE p.agent_id=%(agent)s AND p.turn_id IS NULL AND p.block_id IS NOT NULL
      AND p.seq > GREATEST(s.retention_floor, (SELECT seq FROM opened))
      AND p.seq < (SELECT max(seq) FROM sealed)
      AND p.visible AND p.kind='input_ack' AND p.provenance='inbound'
)
INSERT INTO runtime_source_facts
    (binding_id, source_kind, fact_key, content_digest, source_offset)
SELECT r.binding_id, 'record',
       concat(%(before)s::text, lpad(r.seq::text,19,'0'), ':', lpad(p.seq::text,19,'0')),
       encode(r.anchor_digest, 'hex'), r.start_pos
FROM sealed r
JOIN pickups p ON p.seq<r.seq AND p.epoch=r.epoch AND p.context_id=r.context_id
WHERE CASE WHEN p.pos IS NOT NULL THEN (r.start_pos, r.block_pos) < (p.pos, p.block)
           ELSE r.recorded_at < date_trunc('second', p.started_at)
                OR r.observed_at < p.started_at
      END
ON CONFLICT DO NOTHING
"""
