# meiva:link gateway/agents/docs/agents-router/router-spawn.md

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import LiteralString, Protocol
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from base.agents.incarnation.visibility import set_visibility_async
from base.agents.incarnation.write_lease import AGENT_LOCK_TARGET, owner_lock_label
from base.agents.messages.inbound import PASSIVE_INBOUND_KEY
from base.agents.messages.kwargs import NoteTag
from base.agents.observation.harness_background import (
    AgentHarnessBackground,
    write_harness_background,
)
from base.agents.observation.shell_counts import write_shell_counts
from base.agents.recovery.breaker import clear_recovery_halt
from base.api_contracts.agent_contract import AgentNotFound, AgentStatus
from base.db.protocols import AsyncConnectionLike, AsyncPool
from base.db.rows import IdRow
from base.db.transaction import async_write_transaction
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.lm.harness import BackgroundWorkReporting
from base.log import logger
from base.native_process.runtime_incarnation import StaleIncarnationError
from base.telemetry import emit_prepared
from base.telemetry.audit_events import prepare_event_log, record_audit_async
from ops.cluster_status import ShellCleanup, agent_shell_counts, kill_agent_shells
from ops.rpc_schemas import ReleaseAgentRequest, ReleaseAgentResponse
from services.agent_runner.agent_host.runtime import (
    AgentRuntime,
    HarnessSessions,
    holds_background_work,
)


@dataclass(frozen=True)
class ReleaseTarget:
    status: str
    session_index: int
    runtime_generation: UUID | None
    runtime_owner: UUID | None
    last_admission_at: datetime | None


_RELEASE_TARGET: LiteralString = (
    "SELECT status, session_index, runtime_generation, runtime_owner, last_admission_at "
    "FROM agents_meta WHERE id = "
)


class _KillShells(Protocol):
    def __call__(self, agent_id: int, *, before_session_index: int, home: Path) -> ShellCleanup: ...


async def _release_target(
    conn: AsyncConnectionLike, agent_id: int, machine: str, *, lock: bool = False
) -> ReleaseTarget | None:
    async with conn.cursor(row_factory=class_row(ReleaseTarget)) as cur:
        if lock:
            _ = await cur.execute(
                _RELEASE_TARGET + AGENT_LOCK_TARGET + " AND machine = %s FOR UPDATE",
                (agent_id, owner_lock_label(agent_id, stacklevel=2), machine),
            )
        else:
            _ = await cur.execute(
                _RELEASE_TARGET + "%s AND machine = %s",
                (agent_id, machine),
            )
        return await cur.fetchone()


async def release_resources(
    agent_id: int,
    body: ReleaseAgentRequest,
    *,
    pool: AsyncPool,
    bus: EventBus,
    machine: str,
    home: Path,
    kill_shells: _KillShells = kill_agent_shells,
) -> ReleaseAgentResponse:
    async with pool.connection() as conn:
        target = await _release_target(conn, agent_id, machine)
    if target is None:
        raise AgentNotFound(f"agent {agent_id} is no longer on {machine}")
    if AgentStatus(target.status) != AgentStatus.IDLING:
        raise RuntimeError(f"agent {agent_id} did not settle to idling")
    shells = await asyncio.to_thread(
        kill_shells, agent_id, before_session_index=target.session_index, home=home
    )
    async with async_write_transaction(pool) as conn:
        if await _release_target(conn, agent_id, machine, lock=True) != target:
            raise StaleIncarnationError(f"agent {agent_id} changed during shell release")
        if shells.fenced:
            _ = await conn.execute(
                "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id < %s",
                (agent_id, target.session_index),
            )
        async with conn.cursor(row_factory=class_row(IdRow)) as cur:
            _ = await cur.execute(
                "UPDATE schedules SET enabled = FALSE, status = 'cancelled', "
                "next_launch_at = NULL, updated_at = now() "
                "WHERE owner_agent_id = %s "
                "AND status NOT IN ('completed', 'cancelled') RETURNING id",
                (agent_id,),
            )
            cancelled = sorted(row.id for row in await cur.fetchall())
        visibility_supported: bool | None = None
        if body.hide:
            _ = await set_visibility_async(conn, agent_id, visible=False)
            visibility_supported = True
        await clear_recovery_halt(conn, agent_id)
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


def collect_harness_background(
    runtimes: Mapping[int, AgentRuntime], *, now: float
) -> dict[int, AgentHarnessBackground]:
    return {
        agent_id: AgentHarnessBackground(harness=runtime.harness.value, items=pending.items)
        for agent_id, runtime in list(runtimes.items())
        if isinstance(runtime.harness_bridge, BackgroundWorkReporting)
        and (pending := runtime.harness_bridge.background_work().pending_at(now)).items
    }


async def sync_retired_background(
    agent_id: int,
    *,
    had_background: bool,
    sync_background: Callable[[], Awaitable[bool]] | None,
    bus: EventBus,
    machine: str,
    runtimes: Mapping[int, AgentRuntime],
    now: float,
) -> None:
    if sync_background is not None:
        _ = await sync_background()
    elif had_background:
        _ = await write_harness_background(
            bus, machine, collect_harness_background(runtimes, now=now)
        )
        await publish_agent_updated(bus, agent_id)


type BackgroundSyncHooks = tuple[Callable[[], None], Callable[[], Awaitable[bool]]]


async def retire_resident_runtime(
    agent_id: int,
    *,
    runtimes: dict[int, AgentRuntime],
    sessions: HarnessSessions,
    bg_sync: BackgroundSyncHooks | None,
    bus: EventBus,
    machine: str,
    now: float,
) -> None:
    on_background_change, sync_background = bg_sync if bg_sync is not None else (None, None)
    runtime = runtimes.pop(agent_id, None)
    had_bg = runtime is not None and holds_background_work(runtime)
    if runtime is not None:
        sessions.retire(agent_id, runtime)
        if had_bg and on_background_change is not None:
            on_background_change()
    await sessions.join(agent_id)
    await sync_retired_background(
        agent_id,
        had_background=had_bg,
        sync_background=sync_background,
        bus=bus,
        machine=machine,
        runtimes=runtimes,
        now=now,
    )


async def clear_closed_background(
    bus: EventBus,
    machine: str,
    closed: Sequence[tuple[int, AgentRuntime]],
    *,
    force_clear: bool = False,
) -> None:
    had_bg_ids = [agent_id for agent_id, runtime in closed if holds_background_work(runtime)]
    if not had_bg_ids and not force_clear:
        return
    _ = await write_harness_background(bus, machine, {})
    for agent_id in had_bg_ids:
        await publish_agent_updated(bus, agent_id)


async def close_resident_runtimes(
    sessions: HarnessSessions,
    bus: EventBus,
    machine: str,
    runtimes: dict[int, AgentRuntime],
    *,
    force_clear: bool = False,
) -> None:
    closing = list(runtimes.items())
    runtimes.clear()
    for agent_id, runtime in closing:
        error = await sessions.close_resident(agent_id, runtime)
        if error is not None:
            logger.opt(exception=error).warning(
                "closing an external harness session failed during shutdown",
                event="harness_close_failed",
                agent_id=agent_id,
            )
    await sessions.aclose()
    await clear_closed_background(bus, machine, closing, force_clear=force_clear)
