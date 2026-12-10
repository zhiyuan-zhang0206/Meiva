from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from agent.llm.errors import FatalLLMStreamError, HarnessTurnHaltedError, HarnessTurnRetryError
from agent.preparation.external import (
    ExternalPreparationImportRequiredError,
    activate_external_preparation,
)
from agent.runtime.control import ModelInterruptedError
from agent.runtime.external import harness_activity
from agent.runtime.external.auth_retirement import (
    auth_allows_foreground,
    begin_auth_retirement,
    finish_auth_retirement,
)
from agent.runtime.external.harness_inbox import (
    has_only_ordinary_pending,
    settle_stale_interrupts,
)
from agent.runtime.external.harness_interrupt import (
    HarnessTimeline,
    TimelineNotifications,
    announce_interrupt,
    await_foreground,
)
from agent.runtime.external.harness_read_sink import ReadTimelineSink
from agent.runtime.external.harness_run import ForegroundRun
from agent.runtime.external.lost_turn import report_lost_turn
from agent.runtime.external.output_evidence import output_evidence
from agent.runtime.external.stop import record_harness_exit as record_harness_exit
from agent.runtime.external.stop import record_retired_stops as record_retired_stops
from agent.runtime.external.stop import recover_external_stops
from agent.runtime.external.submission import restart_owed
from agent.runtime.external.turn_input import ForegroundInput
from base.agents.context import MeivaContext
from base.agents.history.transcript_timeline.record.harness import (
    record_location,
    session_file,
    unreadable_file,
)
from base.agents.messages.inbound import InterruptReason
from base.agents.recovery.breaker import (
    HALT_REASON_HARNESS_AUTH,
    HALT_REASON_PREPARATION_IMPORT,
    HALT_REASON_QUOTA_EXHAUSTED,
    HALT_REASON_TURN_STALLED,
)
from base.api_contracts.agent_contract import Harness
from base.db.protocols import AsyncConnectionLike
from base.events.live.publisher import AgentEventPublisher
from base.lm.harness import (
    HarnessBridge,
    HarnessClosedError,
    HarnessSetupError,
    HarnessTurnFaultedError,
    HarnessTurnStalledError,
    StreamEndReason,
    TurnEngine,
    fault_is_quota_exhaustion,
    fault_is_request_blocked,
    sanitize_error_text,
)
from base.lm.harness.cancel import CancelReport
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.registry import FileSessionRegistry
from base.log import logger
from base.paths import harness_sessions_dir, workspace_dir

REQUEST_BLOCKED_RETRY_WAITS_SECONDS = (15.0, 30.0, 60.0, 120.0, 240.0)
REQUEST_BLOCKED_REASON = "request_blocked"
RETRY_AFTER_BLOCKED_REQUEST = (
    "Your last request was blocked before it reached the API (a network egress outage), so the "
    "messages above were not processed. Continue from where you stopped."
)


@dataclass(frozen=True, slots=True)
class ExternalTurnResult:
    non_human_wake: bool
    pending_inputs: list[dict[str, str]]
    interrupted: InterruptReason | None = None
    clean_eof: bool = False
    cancellation: CancelReport | None = None


def _is_quota_exhaustion(
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> bool:
    outcome = exc.outcome if isinstance(exc, HarnessTurnFaultedError) else None
    return fault_is_quota_exhaustion(
        outcome=outcome, fallback_text=str(exc) if outcome is None else None
    )


# meiva:note
# The breaker's reason when the abort halts the agent instead of failing the turn: the harness ran out
# of quota, or the turn stalled (`HarnessTurnStalledError`). Any other abort is a failed turn.
def _halt_reason(
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> str | None:
    if isinstance(exc, HarnessTurnStalledError):
        return HALT_REASON_TURN_STALLED
    if _is_quota_exhaustion(exc):
        return HALT_REASON_QUOTA_EXHAUSTED
    return None


# meiva:note
# Stop and say so: the aborted turn's inputs go back to the queue, the agent is halted until a new
# message (`harness_inbox.py::settle_halted_turn`), and the warning plus the turn's Error event are
# the alert. When the quota returns, or why a harness went silent, is not this code's guess to make.
def _build_halted_error(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
    reason: str,
    *,
    requeued: tuple[int, ...],
    after_output: bool = False,
) -> HarnessTurnHaltedError:
    harness = ctx.harness.value
    if isinstance(exc, HarnessTurnStalledError):
        detail = (
            sanitize_error_text(f"{harness} harness turn stalled: {exc}")
            or f"{harness} harness turn stalled"
        )
        msg = (
            "harness turn stalled after partial output without a reply; session retired and "
            "the agent halted without requeuing delivered inputs"
            if after_output
            else "harness turn stalled; session retired, inputs requeued and the agent halted "
            "until a new message"
        )
        logger.warning(
            msg,
            event="harness_turn_stalled",
            agent_id=agent_id,
            harness=harness,
            model=bridge.model,
            silent_seconds=round(exc.silent_seconds, 1),
            stall_seconds=exc.stall_seconds,
            requeued_inbound_ids=list(requeued),
            requeued_count=len(requeued),
            reason=detail,
        )
    elif reason == HALT_REASON_HARNESS_AUTH:
        detail = (
            sanitize_error_text(f"{harness} authentication failed: {exc}")
            or f"{harness} authentication failed"
        )
    else:
        detail = (
            sanitize_error_text(f"{harness} harness quota exhausted: {exc}")
            or f"{harness} harness quota exhausted"
        )
        msg = (
            "harness turn aborted due to quota exhaustion after delivering output; agent halted "
            "without requeuing delivered inputs"
            if after_output
            else "harness turn aborted due to quota exhaustion; inputs requeued and the agent "
            "halted until a new message"
        )
        logger.warning(
            msg,
            event="harness_quota_exhausted",
            agent_id=agent_id,
            harness=harness,
            model=bridge.model,
            requeued_inbound_ids=list(requeued),
            requeued_count=len(requeued),
            reason=detail,
        )
    return HarnessTurnHaltedError(detail, reason=reason, requeued_inbound_ids=requeued)


async def _settle_halted_turn(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    projector: TimelineNotifications,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
    reason: str,
) -> HarnessTurnHaltedError:
    turn_id = exc.turn_id if isinstance(exc, HarnessTurnFaultedError) else None
    keep_session = (
        reason == HALT_REASON_QUOTA_EXHAUSTED
        and isinstance(exc, HarnessTurnFaultedError)
        and exc.outcome is not None
        and not exc.retire_session
    )
    settlement = await run.settle_halted_turn(
        turn_id=turn_id,
        reason=reason,
        record_breaker=reason != HALT_REASON_HARNESS_AUTH,
        keep_session=keep_session,
    )
    if settlement.answered_in_record:
        projector.post(projector.sink.finish)
        logger.warning(
            "persisted harness transcript already contains output for halted-turn input(s); "
            "refusing to requeue",
            agent_id=agent_id,
            harness=ctx.harness.value,
            suppressed_keys=list(settlement.answered_in_record),
            requeued_inbound_ids=list(settlement.requeued),
        )
    after_output = bool(settlement.answered_in_record) and not settlement.requeued
    return _build_halted_error(
        ctx,
        agent_id,
        bridge,
        exc,
        reason,
        requeued=settlement.requeued,
        after_output=after_output,
    )


async def _retire_failed_session(bridge: TurnEngine, *, reason: str) -> bool:
    try:
        await bridge.retire(reason=reason)
    except (OSError, RuntimeError):
        logger.opt(exception=True).warning("could not retire the failed harness session")
        return False
    return True


def _authentication_rejected(
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> bool:
    return (
        isinstance(exc, HarnessTurnFaultedError)
        and exc.outcome is not None
        and session_recycle_reason(exc.outcome) is not None
    )


async def _persist_exit(ctx: MeivaContext, agent_id: int, bridge: TurnEngine) -> None:
    if ctx.ops_pool is not None and bridge.exit_code is not None:
        await record_harness_exit(
            ctx.ops_pool, agent_id, bridge.exit_code, ctx.original_incarnation
        )


async def _apply_transport_failure(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
    *,
    auth_failure: bool,
) -> None:
    auth_target = None
    if auth_failure:
        if isinstance(bridge, HarnessBridge) and isinstance(exc, HarnessTurnFaultedError):
            auth_target = await begin_auth_retirement(ctx, agent_id, bridge, exc.turn_id)
        else:
            await run.record_halt(reason=HALT_REASON_HARNESS_AUTH)
    if not isinstance(exc, HarnessTurnFaultedError) or exc.retire_session:
        reason = (
            exc.retire_reason
            if isinstance(exc, HarnessTurnFaultedError) and exc.retire_reason
            else "session unavailable"
        )
        closed = await _retire_failed_session(bridge, reason=reason)
        if run.hosted:
            await _persist_exit(ctx, agent_id, bridge)
        if auth_target is not None and isinstance(bridge, HarnessBridge):
            await finish_auth_retirement(ctx, agent_id, auth_target, bridge, closed=closed)


# meiva:link agent/graph/docs/harness-foreground.md
async def _settle_blocked_request(
    ctx: MeivaContext,
    agent_id: int,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError,
) -> HarnessTurnRetryError:
    settlement = await run.settle_halted_turn(
        turn_id=exc.turn_id,
        reason=REQUEST_BLOCKED_REASON,
        record_breaker=False,
        keep_session=True,
    )
    detail = (
        sanitize_error_text(f"{ctx.harness.value} request blocked before the API: {exc}")
        or f"{ctx.harness.value} request blocked before the API"
    )
    logger.warning(
        "harness request blocked before the API; the turn will be retried",
        event="harness_request_blocked",
        agent_id=agent_id,
        harness=ctx.harness.value,
        requeued_inbound_ids=list(settlement.requeued),
        reason=detail,
    )
    resume_key = f"request-blocked-retry:{exc.turn_id or agent_id}"
    return HarnessTurnRetryError(
        detail, resume_input={"key": resume_key, "prompt": RETRY_AFTER_BLOCKED_REQUEST}
    )


async def _finish_harness_abort(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    projector: TimelineNotifications,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> HarnessTurnHaltedError | HarnessTurnRetryError | None:
    halt_reason = _halt_reason(exc)
    auth_failure = run.hosted and _authentication_rejected(exc)
    await _apply_transport_failure(ctx, agent_id, bridge, run, exc, auth_failure=auth_failure)
    if (
        isinstance(exc, HarnessTurnFaultedError)
        and fault_is_request_blocked(exc.outcome)
        and not run.protocol.has_delivered_output
    ):
        return await _settle_blocked_request(ctx, agent_id, run, exc)
    if auth_failure:
        halt_reason = HALT_REASON_HARNESS_AUTH
    if halt_reason is not None and not run.protocol.has_delivered_output:
        return await _settle_halted_turn(ctx, agent_id, bridge, projector, run, exc, halt_reason)

    produced_output = run.protocol.has_activity
    marked = await run.retire_unconfirmed()
    if produced_output:
        projector.post(partial(projector.sink.finish, error=str(exc)))
    elif marked:
        report_lost_turn(ctx, agent_id, marked, run.last_key, exc)
    if halt_reason is not None:
        # meiva:note
        # Requeuing delivered inputs and tripping the recovery breaker are separate decisions:
        # after partial output (tools or text deltas) without a completed reply, already-delivered
        # inputs cannot safely be re-executed, while the recovery breaker still halts automatic
        # wakes for both quota exhaustion and genuine pre-reply stalls.
        if not auth_failure:
            await run.record_halt(reason=halt_reason)
        return _build_halted_error(
            ctx,
            agent_id,
            bridge,
            exc,
            halt_reason,
            requeued=(),
            after_output=True,
        )
    return None


def _session_died(exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError) -> bool:
    if isinstance(exc, HarnessTurnFaultedError) and exc.outcome is not None:
        return False
    return _halt_reason(exc) is None


async def _cut_by_host_exit(
    ctx: MeivaContext,
    agent_id: int,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> bool:
    return ctx.host_exiting() and _session_died(exc) and await restart_owed(ctx, agent_id)


async def _settle_exit_cut(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    projector: TimelineNotifications,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> ExternalTurnResult:
    await bridge.retire(reason="session unavailable")
    produced_output = run.protocol.has_activity
    marked = await run.retire_unconfirmed()
    projector.post(partial(projector.sink.finish, interrupted=True))
    if marked and not produced_output:
        report_lost_turn(ctx, agent_id, marked, run.last_key, exc)
    logger.info(
        "harness session died during the host's graceful exit; the turn is handed to the "
        "restart the exit wrote ({detail})",
        agent_id=agent_id,
        harness=ctx.harness.value,
        retired_inputs=marked,
        detail=sanitize_error_text(str(exc)) or type(exc).__name__,
    )
    return ExternalTurnResult(run.protocol.non_human_wake, [], InterruptReason.RESTART)


async def external_foreground_allowed(ctx: MeivaContext, agent_id: int) -> bool:
    return await recover_external_stops(ctx, agent_id) and await auth_allows_foreground(
        ctx, agent_id
    )


class ExternalQueueChangedError(RuntimeError):
    pass


async def _require_ordinary_queue(agent_id: int, conn: AsyncConnectionLike) -> None:
    if not await has_only_ordinary_pending(conn, agent_id):
        raise ExternalQueueChangedError("the ordinary inbox head requires control or recovery")


async def run_external_turn(
    state: ForegroundInput,
    ctx: MeivaContext,
    agent_id: int,
    event_publisher: AgentEventPublisher,
    *,
    timeline: HarnessTimeline | None = None,
) -> ExternalTurnResult:
    if state.direct:
        try:
            await activate_external_preparation(
                ctx,
                agent_id,
                before_activation=partial(_require_ordinary_queue, agent_id)
                if state.check_ordinary_queue
                else None,
            )
        except ExternalPreparationImportRequiredError as exc:
            raise HarnessTurnHaltedError(str(exc), reason=HALT_REASON_PREPARATION_IMPORT) from exc
    bridge = ctx.require_harness_bridge()
    ctx.turn_progress.mark(agent_id)
    session_id = _session_of(ctx, agent_id, ctx.harness.value)
    if timeline is not None:
        sink: HarnessTimeline = timeline
        recorded_output = None
    else:
        read_sink = ReadTimelineSink(
            ctx,
            agent_id,
            event_publisher,
            non_human_wake=state.non_human_wake,
            session_id=session_id,
        )
        sink = read_sink
        recorded_output = read_sink.keys_with_recorded_output
    projector = TimelineNotifications(agent_id, sink)

    run = ForegroundRun(
        ctx,
        agent_id,
        bridge,
        projector,
        state,
        event_publisher,
        usage=harness_activity.TurnUsage(ctx, agent_id, lambda: bridge.model, session_id),
        check_completed_record=partial(_completed_record_error, ctx, agent_id, session_id),
        stall_seconds=ctx.require_agent().read("agent", "harness_turn_stall_seconds"),
        keys_with_recorded_output=recorded_output,
        output_evidence=(
            (lambda keys: output_evidence(ctx, agent_id, session_id(), bridge.generation, keys))
            if state.direct
            else None
        ),
    )
    if not await settle_stale_interrupts(
        ctx, agent_id, check_ordinary_queue=state.check_ordinary_queue
    ):
        raise ExternalQueueChangedError("the ordinary inbox head requires control or recovery")
    try:
        async with projector.running():
            return await _run_foreground(ctx, agent_id, bridge, projector, run)
    finally:
        if projector.drain_timed_out and ctx.harness is Harness.CLAUDE_CODE:
            # meiva:link agent/graph/docs/harness-turn.md
            _ = await _retire_failed_session(bridge, reason="timeline drain timed out")


async def _retire_for_clean_exit(
    bridge: TurnEngine,
    run: ForegroundRun,
    exc: HarnessTurnFaultedError | HarnessClosedError | HarnessSetupError,
) -> bool:
    if not isinstance(exc, HarnessClosedError) or _is_quota_exhaustion(exc):
        return False
    end = exc.stream_end
    if (
        end is None
        or end.reason is not StreamEndReason.CLEAN_EOF
        or end.generation <= 0
        or end.generation != bridge.generation
        or end.exit_code != 0
        or not run.settled_for_background_exit(end.parked_turn_id)
    ):
        return False
    return (
        await _retire_failed_session(bridge, reason="session unavailable") and bridge.exit_code == 0
    )


async def _run_foreground(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    projector: TimelineNotifications,
    run: ForegroundRun,
) -> ExternalTurnResult:
    try:
        cancellation = await await_foreground(
            ctx,
            agent_id,
            bridge,
            projector,
            run.execute,
            foreground_turn=run.stop_foreground if run.hosted else None,
            terminal_turn=run.terminal_turn if run.hosted else None,
        )
    except ModelInterruptedError as exc:
        await run.retire_unconfirmed()
        projector.post(partial(projector.sink.finish, interrupted=True))
        return ExternalTurnResult(run.protocol.non_human_wake, [], exc.reason)
    except (HarnessTurnFaultedError, HarnessClosedError, HarnessSetupError) as exc:
        if await _retire_for_clean_exit(bridge, run, exc):
            if run.hosted:
                await _persist_exit(ctx, agent_id, bridge)
            projector.post(projector.sink.finish)
            logger.info(
                "harness session closed after delivering replies while waiting on background "
                "work; session retired and agent idles cleanly ({detail})",
                agent_id=agent_id,
                harness=ctx.harness.value,
                detail=sanitize_error_text(str(exc)) or type(exc).__name__,
            )
            return ExternalTurnResult(
                run.protocol.non_human_wake, run.pending_inputs(), clean_eof=True
            )
        if await _cut_by_host_exit(ctx, agent_id, exc):
            return await _settle_exit_cut(ctx, agent_id, bridge, projector, run, exc)
        halted = await _finish_harness_abort(ctx, agent_id, bridge, projector, run, exc)
        if halted is not None:
            raise halted from exc
        detail = (
            sanitize_error_text(f"{ctx.harness.value} harness turn aborted: {exc}")
            or f"{ctx.harness.value} harness turn aborted"
        )
        raise FatalLLMStreamError(detail) from exc
    except Exception:
        # meiva:note
        # Whatever else goes wrong (a pool timeout past its retries, a failed commit), what was
        # handed over gets an explicit outcome before the error propagates: the host's abort pass
        # would otherwise consume the claimed rows without consulting the harness's record. The
        # original error is the one raised; a failure to record the outcome is logged beside it.
        # meiva:link agent/graph/docs/harness-foreground.md
        try:
            await run.retire_unconfirmed()
        except Exception:
            logger.opt(exception=True).warning(
                "could not record the outcome of inputs handed over before a failure",
                event="harness_unsettled_outcome_failed",
                agent_id=agent_id,
            )
        raise

    projector.post(projector.sink.finish)
    if run.interrupted:
        projector.post_terminal(partial(announce_interrupt, ctx, agent_id))
    return ExternalTurnResult(
        run.protocol.non_human_wake, run.pending_inputs(), cancellation=cancellation
    )


def _session_of(ctx: MeivaContext, agent_id: int, harness: str) -> Callable[[], str | None]:
    registry = FileSessionRegistry(harness_sessions_dir(home=ctx.require_meiva_home()))
    last_live: list[str | None] = [None]

    def current() -> str | None:
        live = getattr(ctx.harness_bridge, "session_id", None)
        if isinstance(live, str):
            last_live[0] = live
            return live
        record = registry.load(agent_id, harness=harness)
        if record is not None:
            return record.session_id
        return last_live[0]

    return current


RECORD_END_WAIT_SECONDS = 2.0
RECORD_END_POLL_SECONDS = 0.25


# meiva:link agent/graph/docs/harness-turn.md
async def _completed_record_error(
    ctx: MeivaContext, agent_id: int, session_id: Callable[[], str | None]
) -> HarnessSetupError | None:
    harness = ctx.harness.value
    environ = ctx.require_environ()
    workspace = workspace_dir(agent_id, home=ctx.require_meiva_home())
    clock = ctx.require_clock()
    deadline = clock.monotonic() + RECORD_END_WAIT_SECONDS
    while True:
        sid = session_id()
        if (
            sid is not None
            and await asyncio.to_thread(session_file, harness, environ, workspace, sid) is not None
        ):
            return None
        if clock.monotonic() >= deadline:
            break
        await clock.asleep(RECORD_END_POLL_SECONDS)

    name = (
        None
        if sid is None
        else await asyncio.to_thread(
            unreadable_file, harness, environ, sid, packed_is_readable=False
        )
    )
    if name is not None:
        logger.warning(
            "the record of session {session_id} is in a form the live timeline does not read: {name}",
            event="harness_record_unreadable",
            agent_id=agent_id,
            session_id=sid,
            name=name,
        )
    where = record_location(harness, environ, workspace)
    return HarnessSetupError(
        f"the record of the {harness} session {sid or '(not started)'} was not found "
        f"in {where} or any other project directory; nothing of this turn can be shown or delivered"
    )
