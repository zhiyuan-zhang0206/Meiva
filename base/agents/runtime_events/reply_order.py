from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

REPLY_BEFORE_PICKUP = "timeline-reply-before-pickup:"


@dataclass(frozen=True)
class ObservedReplyOrder:
    digest: str
    before_work_block: UUID | None


async def remember_replies_before_pickup(
    conn: AsyncConnection,
    agent_id: int,
    epoch: int,
    context: UUID,
    origin: str,
    process_generation: int,
    turn: UUID,
    pickup_keys: Sequence[bytes],
    replies: Mapping[UUID, ObservedReplyOrder],
) -> None:
    if not replies:
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        SELECT b.binding_id, 'record',
            concat(%s::text, p.context_id, ':', %s::uuid, ':', r.block, ':',
                CASE WHEN r.before_work_block IS NOT NULL THEN '1-' || r.before_work_block::text || ':' END,
                lpad(p.seq::text,19,'0')),
            r.digest, w.complete_position
        FROM runtime_record_bindings b
        JOIN runtime_source_watermarks w USING (binding_id)
        CROSS JOIN LATERAL (
            SELECT e.context_id, e.seq FROM agent_runtime_events e
            JOIN inbound_messages i ON i.id=e.fact_ref AND i.agent_id=e.agent_id
            WHERE e.agent_id=b.agent_id AND e.epoch=b.epoch AND e.context_id=%s
              AND e.source_key=ANY(%s) AND e.visible AND e.kind='input_ack'
              AND e.provenance='inbound' AND e.turn_id IS NULL
              AND e.started_at=e.ended_at AND i.kind='chat' AND i.source='user'
            ORDER BY e.seq LIMIT 1
        ) p
        CROSS JOIN unnest(%s::uuid[], %s::text[], %s::uuid[]) AS r(block,digest,before_work_block)
        WHERE b.agent_id=%s AND b.epoch=%s AND b.state='active' AND w.source_kind='record'
          AND b.process_generation=%s AND concat(b.epoch, '/', b.harness, '/', b.session_id)=%s
        ON CONFLICT DO NOTHING
        """,
        (
            REPLY_BEFORE_PICKUP,
            turn,
            context,
            list(pickup_keys),
            list(replies),
            [reply.digest for reply in replies.values()],
            [reply.before_work_block for reply in replies.values()],
            agent_id,
            epoch,
            process_generation,
            origin,
        ),
    )
