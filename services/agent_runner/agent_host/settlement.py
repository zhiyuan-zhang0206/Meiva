"""Settle an ended hosted runtime and publish its fenced failure report."""

from __future__ import annotations

import asyncio

from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import settle_and_stamp_turn
from base.events.live.bus import EventBus
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime import TurnOutcome
from services.agent_runner.agent_host.stall_guard import HostRestartRequiredError

__all__ = ["close_hosted_turn"]


async def close_hosted_turn(
    _pool: AsyncConnectionPool,
    control_pool: AsyncConnectionPool,
    bus: EventBus,
    incarnation: RuntimeIncarnation,
    outcome: TurnOutcome,
) -> None:
    """Publish runtime settlement after the invocation has committed its checkpoint."""
    legacy_claims = (
        "aborted" if outcome.aborted else "completed" if outcome.completed_idle else None
    )
    settlement = await settle_and_stamp_turn(
        control_pool,
        incarnation,
        bus=bus,
        exited=outcome.exited,
        crashed=outcome.crashed,
        fatal_reason=outcome.fatal_reason,
        legacy_claims=legacy_claims,
    )
    if outcome.failure_report is not None:
        cut_off = (
            settlement.stamp is not None and settlement.stamp.applied if outcome.crashed else True
        )
        if cut_off and settlement.settled:
            report, outcome.failure_report = outcome.failure_report, None
            await report()
        else:
            logger.error(
                "turn Error withheld: its fatal cutoff or owner settlement is unproven",
                agent_id=incarnation.agent_id,
            )


async def wait_shielded_task[T](task: asyncio.Task[T], *, timeout_s: float) -> bool:
    """Observe one cleanup task within a fixed bound, including repeated cancellation."""
    cancelled = False
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise HostRestartRequiredError("hosted cleanup exceeded its finite deadline")
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            cancelled = True
    return cancelled
