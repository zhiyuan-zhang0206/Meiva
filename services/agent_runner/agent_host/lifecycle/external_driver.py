from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from psycopg_pool import AsyncConnectionPool

from agent.db import ClaimedInbound, claim_inbound_batch
from agent.llm.errors import FatalLLMStreamError, HarnessTurnHaltedError, HarnessTurnRetryError
from agent.llm.user_delivery import delivery_baseline
from agent.ownership.hosted import LifecycleApplyAttempt, PrepareLifecycle, turn_crash_marked
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.preparation.external_context import build_grounded_handoff
from agent.preparation.inbound import is_human_wake_item
from agent.preparation.prompt.context_notes import ongoing_context
from agent.runtime.external.harness_inbox import (
    claimed_deliverable,
    due_continuation_row,
    peek_head_batch,
)
from agent.runtime.external.session import (
    REQUEST_BLOCKED_RETRY_WAITS_SECONDS,
    ExternalQueueChangedError,
    ExternalTurnResult,
    external_foreground_allowed,
    run_external_turn,
)
from agent.runtime.external.turn_input import ForegroundInput
from base.agents.context import MeivaContext
from base.agents.epochs.extent import extent_reader_at
from base.agents.messages.inbound import (
    EXTERNAL_LIFECYCLE_INBOUND_KINDS,
    InboundKind,
    InterruptReason,
)
from base.db.protocols import AsyncPool
from base.deploy.lifecycle.host_exit_message import HOST_RESTART_SOURCE
from base.events.live.projection import Error
from base.events.live.publisher import AgentEventPublisher
from base.lm.harness import HarnessBridge, format_fatal_reason
from base.log import logger
from base.telemetry.tracing import link_inbox_input, turn_span
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.lifecycle.restart import apply_lifecycle_command


def _refresh_handoff(ctx: MeivaContext, agent_id: int) -> None:
    bridge = ctx.require_harness_bridge()
    if not isinstance(bridge, HarnessBridge):
        return
    handoff = build_grounded_handoff(ctx, agent_id=agent_id)
    if bridge.session_id is None:
        ongoing = ongoing_context(ctx, agent_id)
        if ongoing:
            handoff = replace(handoff, instruction=f"{handoff.instruction}\n\n{ongoing}")
        bridge.set_handoff(handoff)


async def _apply_control(
    ctx: MeivaContext,
    item: ClaimedInbound,
    *,
    previous: InterruptReason | None,
    control_pool: AsyncPool,
    drop_agent: Callable[[int], None],
    wake_resumed: Callable[[int], object],
    join_session: Callable[[int], Awaitable[None]],
    prepare: PrepareLifecycle | None,
) -> TurnOutcome:
    agent_id = item.agent_id
    home = ctx.require_meiva_home()
    resume = item.kind == InboundKind.RESTART and (
        previous is InterruptReason.RESTART
        or item.source == "self"
        or (item.source == HOST_RESTART_SOURCE and await turn_crash_marked(control_pool, agent_id))
    )
    if prepare is None:
        drop_agent(agent_id)
        await join_session(agent_id)
    kind = await apply_lifecycle_command(
        control_pool,
        ctx.require_original_incarnation(agent_id),
        bus=ctx.require_bus(),
        resume_turn=resume,
        read_extent=extent_reader_at(home, ctx.require_environ()),
        attempt=LifecycleApplyAttempt(item.id),
        prepare=prepare,
    )
    if kind == "restart" and resume:
        _ = wake_resumed(agent_id)
    return TurnOutcome(exited=False, crashed=False)


def _failed_turn(ctx: MeivaContext, agent_id: int, error: FatalLLMStreamError) -> TurnOutcome:
    detail = format_fatal_reason(error)
    logger.warning("external turn aborted: {detail}", detail=detail, agent_id=agent_id)
    if not isinstance(error, HarnessTurnHaltedError):
        return TurnOutcome(exited=False, crashed=True, aborted=True)

    bus = ctx.require_bus()
    event = Error(
        agent_id=agent_id,
        content=detail,
        error_class=type(error).__name__,
        reason=error.reason,
        blocked=True,
    ).model_dump_json()

    async def report() -> None:
        _ = await bus.publish_best_effort(event, context="settled external turn Error")

    return TurnOutcome(exited=False, crashed=False, aborted=True, failure_report=report)


# meiva:link agent/graph/docs/harness-foreground.md
async def _run_turn(
    inputs: ForegroundInput,
    ctx: MeivaContext,
    agent_id: int,
    publisher: AgentEventPublisher,
    *,
    waits: Sequence[float],
) -> ExternalTurnResult:
    retries = 0
    resume: dict[str, object] | None = None
    while True:
        try:
            return await run_external_turn(inputs, ctx, agent_id, publisher)
        except HarnessTurnRetryError as blocked:
            if retries >= len(waits):
                raise FatalLLMStreamError(str(blocked)) from blocked
            logger.warning(
                "external turn request blocked before the API; retrying in {wait}s "
                "(retry {retry}/{limit})",
                wait=waits[retries],
                retry=retries + 1,
                limit=len(waits),
                agent_id=agent_id,
            )
            await ctx.require_clock().asleep(waits[retries])
            retries += 1
            kept = (item for item in inputs.harness_inputs if item is not resume)
            resume = blocked.resume_input
            inputs = replace(inputs, harness_inputs=(*kept, resume), check_ordinary_queue=False)


async def _foreground_input(
    ctx: MeivaContext,
    agent_id: int,
    inputs: ForegroundInput,
    *,
    ordinary_head: Sequence[ClaimedInbound],
) -> ForegroundInput | None:
    claimed: Sequence[ClaimedInbound]
    if ordinary_head:
        head, claimed = ordinary_head, ()
    else:
        head = await peek_head_batch(ctx, agent_id, direct=True)
        claimed = await claimed_deliverable(ctx, agent_id, include_deferred=False, direct=True)
    if not (
        head
        or claimed
        or inputs.harness_inputs
        or ctx.require_harness_bridge().has_unpresented_turn
        or await due_continuation_row(ctx, agent_id) is not None
    ):
        return None
    return replace(
        inputs,
        non_human_wake=not any(is_human_wake_item(item) for item in (*claimed, *head)),
        user_delivery_baseline=await delivery_baseline(ctx, agent_id),
        check_ordinary_queue=bool(ordinary_head),
    )


async def _ordinary_head(ctx: MeivaContext, agent_id: int) -> Sequence[ClaimedInbound]:
    bridge = ctx.require_harness_bridge()
    incarnation = ctx.original_incarnation
    if incarnation is None or incarnation.agent_id != agent_id:
        return ()
    lease = incarnation.write_lease
    if (
        lease is None
        or not isinstance(bridge, HarnessBridge)
        or not bridge.session_active
        or bridge.has_unpresented_turn
        or bridge.auth_retirement_pending
        or bridge.session_id is None
        or (lease.session_id is not None and bridge.session_id != lease.session_id)
    ):
        return ()
    return await peek_head_batch(ctx, agent_id, direct=True, ordinary_pending_only=True)


async def _claim_controls(
    pool: AsyncConnectionPool,
    ctx: MeivaContext,
    agent_id: int,
    ordinary_head: Sequence[ClaimedInbound],
) -> list[ClaimedInbound]:
    if ordinary_head:
        return []
    return await claim_inbound_batch(
        pool,
        agent_id,
        deliverable_by_harness=True,
        external_delivery_kinds=EXTERNAL_LIFECYCLE_INBOUND_KINDS,
        incarnation=ctx.original_incarnation,
    )


async def drive_external(
    agent_id: int,
    ctx: MeivaContext,
    *,
    control_pool: AsyncPool,
    drop_agent: Callable[[int], None],
    wake_resumed: Callable[[int], object],
    join_session: Callable[[int], Awaitable[None]],
    prepare_lifecycle: PrepareLifecycle | None = None,
    blocked_retry_waits: Sequence[float] = REQUEST_BLOCKED_RETRY_WAITS_SECONDS,
) -> TurnOutcome:
    pool = ctx.ops_pool
    publisher = ctx.event_publisher
    if pool is None or publisher is None:
        raise RuntimeError("hosted external work needs its inbox and event publisher")
    inputs = ForegroundInput(non_human_wake=True, user_delivery_baseline=None, direct=True)
    previous: InterruptReason | None = None
    turn = 0
    ordinary_head = await _ordinary_head(ctx, agent_id)
    try:
        while True:
            commands = await _claim_controls(pool, ctx, agent_id, ordinary_head)
            for item in commands:
                link_inbox_input(item.trace_context)
            if commands and commands[0].durable_lifecycle:
                return await _apply_control(
                    ctx,
                    commands[0],
                    previous=previous,
                    control_pool=control_pool,
                    drop_agent=drop_agent,
                    wake_resumed=wake_resumed,
                    join_session=join_session,
                    prepare=prepare_lifecycle,
                )
            if not await external_foreground_allowed(ctx, agent_id):
                return TurnOutcome(exited=False, crashed=False)
            candidate = await _foreground_input(ctx, agent_id, inputs, ordinary_head=ordinary_head)
            if candidate is None:
                return TurnOutcome(exited=False, crashed=False, completed_idle=turn > 0)
            inputs = candidate
            ordinary_head = ()
            turn += 1
            if turn == 1:
                _refresh_handoff(ctx, agent_id)
            with turn_span(agent_id=agent_id, turn=turn):
                try:
                    result = await _run_turn(
                        inputs, ctx, agent_id, publisher, waits=blocked_retry_waits
                    )
                except ExternalQueueChangedError:
                    turn -= 1
                    continue
                except FatalLLMStreamError as error:
                    return _failed_turn(ctx, agent_id, error)
            previous = result.interrupted or previous
            inputs = replace(inputs, harness_inputs=tuple(result.pending_inputs))
    except RuntimeOwnershipLostError:
        return TurnOutcome(exited=True, crashed=False)
