"""Drive a Native admission through the session port and apply Host lifecycle effects."""

from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal

from agent.db import claim_inbound_batch
from agent.db.native_stop import (
    claim_stall_request,
    claim_stop_request,
    fence_retired_stops,
    seal_unwound_stop,
)
from agent.ownership.hosted import LifecycleApplyAttempt, PrepareLifecycle
from agent.runtime.native_contract import (
    NativeCompletion,
    NativeResume,
    NativeSession,
    NativeStopAuthority,
)
from base.agents.context import MeivaContext
from base.agents.epochs.model import RecordExtentReader
from base.db.protocols import AsyncPool
from base.events.live.bus import EventBus
from base.log import logger
from base.native_process.turn_identity import NativeTurn
from base.telemetry.tracing import turn_span
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.db_recovery import database_phase
from services.agent_runner.agent_host.lifecycle.shells import apply_lifecycle_command

from .completion_decisions import lifecycle_follow_up

type WriteNativeBoundary = Callable[
    [NativeTurn, Literal["opened", "ended"], datetime], Awaitable[None]
]


def prepare_native_inbox(ctx: MeivaContext, agent_id: int) -> MeivaContext:
    if ctx.hosted_resources is None or ctx.ops_pool is None:
        return ctx
    return replace(
        ctx,
        claim_native_inbox=partial(
            claim_inbound_batch, ctx.ops_pool, agent_id, incarnation=ctx.original_incarnation
        ),
    )


def hosted_native_stops(
    ctx: MeivaContext, agent_id: int, *, write_boundary: WriteNativeBoundary
) -> NativeStopAuthority | None:
    incarnation = ctx.original_incarnation
    if incarnation is None or (lease := incarnation.write_lease) is None:
        return None
    pool = ctx.ops_pool
    if pool is None:
        raise RuntimeError("hosted Native turn requires its operations pool")
    _ = incarnation.require_agent(agent_id)

    async def open_turn(number: int) -> NativeTurn:
        await fence_retired_stops(pool, incarnation, number)
        started_at = ctx.require_clock().now()
        turn = NativeTurn(
            agent_id,
            lease.id,
            number,
            partial(claim_stop_request, pool, incarnation, number),
            started_at=started_at,
        )
        await write_boundary(turn, "opened", started_at)
        return turn

    return NativeStopAuthority(
        open_turn,
        partial(claim_stall_request, pool, incarnation),
        partial(seal_unwound_stop, pool, incarnation),
    )


@dataclass(frozen=True)
class InvocationHooks:
    drop_agent: Callable[[int], None]
    wake_resumed: Callable[[int], object]
    home: Path
    bus: EventBus | None = None
    read_extent: RecordExtentReader | None = None
    join_session: Callable[[int], Awaitable[None]] | None = None
    write_native_boundary: WriteNativeBoundary | None = None
    prepare_lifecycle: PrepareLifecycle | None = None


async def drive_native_session(
    agent_id: int,
    ctx: MeivaContext,
    session: NativeSession,
    *,
    resume: NativeResume | None,
    pool: AsyncPool,
    planned_stop: Callable[[], bool],
    hooks: InvocationHooks,
) -> tuple[TurnOutcome, NativeResume | None]:
    if resume is None:
        await session.start()
    else:
        await session.resume(resume)
    try:
        outcome = await _drive_updates(agent_id, ctx, session, pool, planned_stop, hooks)
    finally:
        retained = await session.close()
    return outcome, retained if not outcome.crashed and not outcome.exited else None


async def _drive_updates(
    agent_id: int,
    ctx: MeivaContext,
    session: NativeSession,
    pool: AsyncPool,
    planned_stop: Callable[[], bool],
    hooks: InvocationHooks,
) -> TurnOutcome:
    turn = 0
    async with aclosing(session.updates()) as updates:
        while True:
            turn += 1
            with turn_span(agent_id=agent_id, turn=turn):
                previous = ctx.native_turn
                try:
                    await session.submit(turn)
                    observed = await anext(updates)
                    async with database_phase():
                        completed = await session.reconcile(observed, planned_stop=planned_stop())
                finally:
                    current = ctx.native_turn
                    if (
                        current is not None
                        and current is not previous
                        and hooks.write_native_boundary
                    ):
                        await hooks.write_native_boundary(
                            current, "ended", ctx.require_clock().now()
                        )
                if completed.aborted:
                    return aborted_outcome(completed)
                if completed.lifecycle_requested:
                    return await settle_native_lifecycle(
                        pool, agent_id, ctx, hooks, resume_turn=completed.restart_resumes
                    )
                if completed.idle:
                    return TurnOutcome(exited=False, crashed=False, completed_idle=turn > 1)


def aborted_outcome(completed: NativeCompletion) -> TurnOutcome:
    return TurnOutcome(
        exited=False,
        crashed=completed.crashed,
        aborted=True,
        fatal_reason=completed.fatal_reason,
        failure_report=completed.failure_report,
    )


async def settle_native_lifecycle(
    pool: AsyncPool,
    agent_id: int,
    ctx: MeivaContext,
    hooks: InvocationHooks,
    *,
    resume_turn: bool,
) -> TurnOutcome:
    incarnation = ctx.require_original_incarnation(agent_id)
    hooks.drop_agent(agent_id)
    if hooks.join_session is not None and hooks.prepare_lifecycle is None:
        await hooks.join_session(agent_id)
    bus = hooks.bus or ctx.require_bus()
    async with database_phase():
        kind = await apply_lifecycle_command(
            pool,
            incarnation,
            bus=bus,
            resume_turn=resume_turn,
            home=hooks.home,
            read_extent=hooks.read_extent,
            attempt=LifecycleApplyAttempt(),
            prepare=hooks.prepare_lifecycle,
        )
    logger.info(
        "hosted lifecycle return settled",
        agent_id=agent_id,
        generation=str(incarnation.generation),
        command_kind=kind,
    )
    follow_up = lifecycle_follow_up(kind, resume_turn=resume_turn)
    if follow_up.wake_resumed:
        hooks.wake_resumed(agent_id)
    return TurnOutcome(exited=follow_up.exited, crashed=False)
