"""Settle an ended hosted runtime and publish its fenced failure report."""

from __future__ import annotations

import asyncio

import psycopg
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from redis.exceptions import RedisError

from agent.ownership.hosted import settle_and_stamp_turn
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.runtime.native_faults import HostRestartRequiredError, TurnStallTimeoutError
from base.agents.recovery.breaker import (
    HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS,
    HALT_REASON_TURN_CRASHED,
    record_permanent_reject_turn,
)
from base.api_contracts.agent_contract import Harness
from base.events.live.bus import EventBus
from base.events.live.projection import Error
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.runtime import HarnessCloseFenceError, TurnOutcome

__all__ = ["close_hosted_turn", "crash_halt_reason"]

_NON_HALTING_CRASH_ERRORS = (
    HostRestartRequiredError,
    TurnStallTimeoutError,
    StaleIncarnationError,
    RuntimeOwnershipLostError,
    HarnessCloseFenceError,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    psycopg.errors.TransactionRollback,
    psycopg.errors.LockNotAvailable,
    psycopg.errors.QueryCanceled,
    PoolTimeout,
    RedisError,
)


def crash_halt_reason(exc: Exception) -> str | None:
    return None if isinstance(exc, _NON_HALTING_CRASH_ERRORS) else HALT_REASON_TURN_CRASHED


async def _record_crash_halt(
    control_pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
    reason: str,
) -> None:
    try:
        streak = await record_permanent_reject_turn(
            control_pool,
            incarnation.agent_id,
            reason,
            incarnation=incarnation,
        )
    except StaleIncarnationError:
        logger.debug(
            "skipping crash recovery halt for agent {agent_id} — incarnation is stale",
            agent_id=incarnation.agent_id,
            reason=reason,
        )
        return
    except Exception:
        logger.opt(exception=True).warning(
            "failed to record a turn-crash recovery halt for agent {agent_id}; "
            "the recovery circuit breaker is not updated",
            agent_id=incarnation.agent_id,
            reason=reason,
        )
        return
    if streak == HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
        logger.warning(
            "recovery circuit breaker tripped for agent {agent_id} — automatic "
            "recovery halted after {streak} unhandled turn crash (reason={reason})",
            event="recovery_breaker_halt",
            agent_id=incarnation.agent_id,
            streak=streak,
            reason=reason,
        )


def _external_crash_marker(incarnation: RuntimeIncarnation, outcome: TurnOutcome) -> Error | None:
    lease = incarnation.write_lease
    if (
        lease is None
        or lease.harness == Harness.MEIVA.value
        or not outcome.crashed
        or not outcome.fatal_reason
        or outcome.failure_report is not None
    ):
        return None
    return Error(agent_id=incarnation.agent_id, content=outcome.fatal_reason)


async def close_hosted_turn(
    _pool: AsyncConnectionPool,
    control_pool: AsyncConnectionPool,
    bus: EventBus,
    incarnation: RuntimeIncarnation,
    outcome: TurnOutcome,
    *,
    halt_reason: str | None = None,
) -> None:
    """Publish runtime settlement after the invocation has committed its checkpoint."""
    if halt_reason is not None:
        await _record_crash_halt(control_pool, incarnation, halt_reason)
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
    external_crash = _external_crash_marker(incarnation, outcome)
    if outcome.failure_report is not None or external_crash is not None:
        cut_off = (
            settlement.stamp is not None and settlement.stamp.applied if outcome.crashed else True
        )
        if cut_off and settlement.settled:
            report, outcome.failure_report = outcome.failure_report, None
            if report is not None:
                await report()
            elif external_crash is not None:
                try:
                    _ = await bus.publish_best_effort(
                        external_crash.model_dump_json(), context="settled hosted turn Error"
                    )
                except Exception:
                    logger.opt(exception=True).warning(
                        "publishing the settled turn Error for agent {} failed",
                        incarnation.agent_id,
                    )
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
