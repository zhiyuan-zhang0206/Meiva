# meiva:link gateway/agents/docs/agents-router/router-spawn.md

import asyncio
from dataclasses import dataclass
from pathlib import Path

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from base.agents.incarnation.visibility import set_visibility_async
from base.agents.messages.inbound import PASSIVE_INBOUND_KEY
from base.agents.messages.kwargs import NoteTag
from base.agents.observation.shell_counts import write_shell_counts
from base.api_contracts.agent_contract import AgentNotFound, AgentStatus
from base.db.protocols import AsyncPool
from base.db.rows import IdRow
from base.db.transaction import async_write_transaction
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.telemetry import emit_prepared
from base.telemetry.audit_events import prepare_event_log, record_audit_async
from ops.cluster_status import agent_shell_counts, kill_agent_shells
from ops.rpc_schemas import ReleaseAgentRequest, ReleaseAgentResponse


@dataclass(frozen=True)
class ReleaseTarget:
    status: str
    session_index: int


async def release_resources(
    agent_id: int,
    body: ReleaseAgentRequest,
    *,
    pool: AsyncPool,
    bus: EventBus,
    machine: str,
    home: Path,
) -> ReleaseAgentResponse:
    async with async_write_transaction(pool) as conn:
        async with conn.cursor(row_factory=class_row(ReleaseTarget)) as cur:
            _ = await cur.execute(
                "SELECT status, session_index FROM agents_meta "
                "WHERE id = %s AND machine = %s FOR UPDATE",
                (agent_id, machine),
            )
            target = await cur.fetchone()
        if target is None:
            raise AgentNotFound(f"agent {agent_id} is no longer on {machine}")
        if AgentStatus(target.status) != AgentStatus.IDLING:
            raise RuntimeError(f"agent {agent_id} did not settle to idling")
        shells = await asyncio.to_thread(
            kill_agent_shells, agent_id, before_session_index=target.session_index, home=home
        )
        if shells.fenced:
            _ = await conn.execute(
                "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id < %s",
                (agent_id, target.session_index),
            )
        async with conn.cursor(row_factory=class_row(IdRow)) as cur:
            _ = await cur.execute(
                "UPDATE schedules SET enabled = FALSE, status = 'cancelled', "
                "next_launch_at = NULL, updated_at = now() "
                "WHERE owner_agent_id = %s AND on_owner_terminate = 'cancel' "
                "AND status NOT IN ('completed', 'cancelled') RETURNING id",
                (agent_id,),
            )
            cancelled = sorted(row.id for row in await cur.fetchall())
        visibility_supported = None
        if target.status == "terminated":
            _ = await conn.execute(
                "UPDATE agents_meta SET status = 'idling' WHERE id = %s", (agent_id,)
            )
            _ = await set_visibility_async(conn, agent_id, visible=False)
        if body.hide:
            changed = await set_visibility_async(conn, agent_id, visible=False)
            visibility_supported = changed is not None
        _ = await conn.execute(
            "UPDATE inbound_messages SET status = 'done', "
            "payload = COALESCE(payload, '{}'::jsonb) "
            "|| jsonb_build_object('consumed_without_execution', true, 'released', true) "
            "WHERE agent_id = %s AND status IN ('pending', 'claimed')",
            (agent_id,),
        )
        if body.message is not None:
            _ = await conn.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, payload) "
                "VALUES (%s, %s, 'system_note', %s, %s)",
                (
                    agent_id,
                    f"Runtime resources released by {body.source}. {body.message.strip()}",
                    body.source,
                    Jsonb({"note_tag": NoteTag.LIFECYCLE_RELEASE.value, PASSIVE_INBOUND_KEY: True}),
                ),
            )
        released = await record_audit_async(
            conn,
            prepare_event_log(event_type="agent_release", agent_id=agent_id, source=body.source),
        )
    emit_prepared(released)
    if shells.killed:
        counts = await asyncio.to_thread(agent_shell_counts, home=home)
        _ = await write_shell_counts(bus, machine, counts)
    await publish_agent_updated(bus, agent_id)
    return ReleaseAgentResponse(
        status="idling",
        killed_shell_ids=shells.killed,
        cancelled_schedule_ids=cancelled,
        visibility_supported=visibility_supported,
    )
