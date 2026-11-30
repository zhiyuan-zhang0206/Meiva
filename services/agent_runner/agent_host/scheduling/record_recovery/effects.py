# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.messages.inbound import (
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
)
from base.db.rows import aquery_all
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.bus import EventBus
from base.events.live.projection import AgentUpdated
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import available
from services.agent_runner.agent_host.scheduling.record_recovery.files import SourceCandidate
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource


async def stage_refresh(
    conn: AsyncConnection, prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    if fresh:
        await _stage_input_checks(conn, prepared)
        _ = await conn.execute(
            """
            INSERT INTO runtime_record_refresh_intents (binding_id,source_kind,source_key)
            VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING
            """,
            (
                prepared.binding.binding_id,
                prepared.watermark.source_kind,
                prepared.batch.cut.anchor_digest,
            ),
        )
    return tuple(ref for ref in prepared.watermark.pending_refs if not ref.startswith("ledger:"))


async def _stage_input_checks(conn: AsyncConnection, prepared: PreparedSource) -> None:
    binding = prepared.binding
    if binding.state != "active":
        return
    _ = await conn.execute(
        """
        UPDATE inbound_messages AS input
        SET payload = input.payload || jsonb_build_object(
            %s::text, jsonb_build_object(
                'attempt', input.payload->>%s, 'binding', %s::uuid, 'cut', %s::bigint
            )
        )
        FROM agent_harness_epochs AS epoch
        WHERE input.agent_id=%s AND input.status='claimed' AND input.kind=ANY(%s)
          AND input.payload->>'native_claim_lease' IS NULL
          AND input.payload ? %s AND input.payload ? %s
          AND epoch.agent_id=input.agent_id AND epoch.ended_at IS NULL
          AND epoch.seq=%s AND epoch.session_id=%s AND epoch.harness=%s
          AND COALESCE((input.payload->>%s)::integer, epoch.seq)=epoch.seq
        """,
        (
            EXTERNAL_LATE_RECORD_CHECK,
            INPUT_KEY_FIELD,
            binding.binding_id,
            prepared.batch.cut.position,
            binding.agent_id,
            list(EXTERNAL_INBOUND_KINDS),
            EXTERNAL_DEFERRED,
            INPUT_KEY_FIELD,
            binding.epoch,
            binding.session_id,
            binding.harness,
            EXTERNAL_ATTEMPT_EPOCH,
        ),
    )


@dataclass(frozen=True)
class _Refresh:
    agent_id: int
    binding_id: UUID
    source_kind: str
    source_key: str


async def announce_refreshes(
    pool: AsyncConnectionSource, bus: EventBus, machine: str, limit: int
) -> None:
    async with pool.connection() as conn:
        if not await available(conn):
            return
        pending = await aquery_all(
            conn,
            _Refresh,
            """
            SELECT b.agent_id,i.binding_id,i.source_kind,i.source_key
            FROM runtime_record_refresh_intents i
            JOIN runtime_record_bindings b USING (binding_id)
            WHERE b.machine=%s AND i.announced_at IS NULL
            ORDER BY i.binding_id, i.source_kind, i.source_key LIMIT %s
            """,
            (machine, limit),
        )
    for entry in pending:
        event = AgentUpdated(agent_id=entry.agent_id)
        sent = await bus.publish_best_effort(event.model_dump_json(), context="record_recovery")
        if sent is not None:
            async with async_write_transaction(pool) as conn:
                _ = await conn.execute(
                    """
                    UPDATE runtime_record_refresh_intents SET announced_at=clock_timestamp()
                    WHERE binding_id=%s AND source_kind=%s AND source_key=%s
                      AND announced_at IS NULL
                    """,
                    (entry.binding_id, entry.source_kind, entry.source_key),
                )
