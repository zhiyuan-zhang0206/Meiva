from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.transcript_timeline.project import Projected
from services.agent_runner.agent_host.runtime_timeline import external_input_turn_id, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.model import RECORD, PreparedSource

_IMPLICIT_TURN = "implicit"


@dataclass(frozen=True)
class RecordTurnIds:
    origin: str
    input_turns: dict[str, UUID]

    def id_for(self, provider_turn: str) -> UUID:
        return self.input_turns.get(provider_turn) or timeline_id(self.origin, provider_turn)


async def record_turn_ids(
    conn: AsyncConnection, source: PreparedSource, origin: str, projected: Projected
) -> RecordTurnIds:
    binding = source.binding
    aliases: dict[str, UUID] = {}
    if binding.harness == "codex":
        return RecordTurnIds(origin, aliases)
    for turn, input_key in projected.input_turns:
        if turn in projected.opened_turns:
            _ = aliases.setdefault(
                turn, external_input_turn_id(origin, binding.process_generation, input_key)
            )
    if (prior := await _preceding_turn(conn, source)) is not None:
        aliases[_IMPLICIT_TURN] = prior
    if (
        projected.active_turn is not None
        and (active := aliases.get(projected.active_turn)) is not None
    ):
        position = source.batch.cut.position
        _ = await conn.execute(
            """
            INSERT INTO runtime_source_facts(binding_id,source_kind,fact_key,content_digest,source_offset)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (
                binding.binding_id,
                RECORD,
                _cut_key_prefix(position) + str(active),
                source.batch.cut.anchor_digest,
                position,
            ),
        )
    return RecordTurnIds(origin, aliases)


# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
async def _preceding_turn(conn: AsyncConnection, source: PreparedSource) -> UUID | None:
    result = await conn.execute(
        """
        SELECT head.turn_id
        FROM runtime_source_facts f
        JOIN agent_runtime_streams s ON s.agent_id=%s
        CROSS JOIN LATERAL (
            SELECT e.turn_id,e.kind
            FROM agent_runtime_events e
            WHERE e.agent_id=s.agent_id AND e.context_id=s.context_id
              AND e.kind IN ('turn_opened','turn_ended')
            ORDER BY e.seq DESC LIMIT 1
        ) head
        WHERE f.binding_id=%s AND f.source_kind=%s AND head.kind='turn_opened'
          AND f.fact_key=%s || head.turn_id::text AND f.content_digest=%s
        """,
        (
            source.binding.agent_id,
            source.binding.binding_id,
            RECORD,
            _cut_key_prefix(source.watermark.complete_position),
            source.watermark.anchor_digest,
        ),
    )
    row = await result.fetchone()
    return row[0] if row is not None and isinstance(row[0], UUID) else None


def _cut_key_prefix(position: int) -> str:
    return f"timeline-turn:{position}:"
