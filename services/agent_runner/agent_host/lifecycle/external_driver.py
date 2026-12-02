from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import replace

from agent.db import ClaimedInbound, claim_inbound_batch
from agent.llm.errors import FatalLLMStreamError, HarnessTurnHaltedError
from agent.llm.user_delivery import delivery_baseline
from agent.ownership.hosted import LifecycleApplyAttempt, turn_crash_marked
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.preparation.external_context import build_grounded_handoff
from agent.preparation.inbound import is_human_wake_item
from agent.preparation.prompt.context_notes import ongoing_context
from agent.runtime.external.harness_inbox import (
    claimed_deliverable,
    due_continuation_row,
    peek_head_batch,
)
from agent.runtime.external.session import external_foreground_allowed, run_external_turn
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
from base.lm.harness import HarnessBridge, format_fatal_reason
from base.log import logger
from base.telemetry.tracing import link_inbox_input, turn_span
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.lifecycle.shells import apply_lifecycle_command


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
) -> TurnOutcome:
    agent_id = item.agent_id
    home = ctx.require_meiva_home()
    resume = item.kind == InboundKind.RESTART and (
        previous is InterruptReason.RESTART
        or item.source == "self"
        or (item.source == HOST_RESTART_SOURCE and await turn_crash_marked(control_pool, agent_id))
    )
    drop_agent(agent_id)
    await join_session(agent_id)
    kind = await apply_lifecycle_command(
        control_pool,
        ctx.require_original_incarnation(agent_id),
        bus=ctx.require_bus(),
        resume_turn=resume,
        home=home,
        read_extent=extent_reader_at(home, ctx.require_environ()),
        attempt=LifecycleApplyAttempt(item.id),
    )
    if kind == "restart" and resume:
        _ = wake_resumed(agent_id)
    return TurnOutcome(exited=kind == "terminate", crashed=False)


def _failed_turn(ctx: MeivaContext, agent_id: int, error: FatalLLMStreamError) -> TurnOutcome:
    bus = ctx.require_bus()
    blocked = isinstance(error, HarnessTurnHaltedError)
    detail = format_fatal_reason(error)
    event = Error(
        agent_id=agent_id,
        content=detail,
        error_class=type(error).__name__,
        reason=error.reason if blocked else None,
        blocked=blocked,
    ).model_dump_json()

    async def report() -> None:
        _ = await bus.publish_best_effort(event, context="settled external turn Error")

    logger.warning("external turn aborted: {detail}", detail=detail, agent_id=agent_id)
    return TurnOutcome(
        exited=False, crashed=not blocked, aborted=True, fatal_reason=detail, failure_report=report
    )


async def _foreground_input(
    ctx: MeivaContext, agent_id: int, inputs: ForegroundInput
) -> ForegroundInput | None:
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
    )


async def drive_external(
    agent_id: int,
    ctx: MeivaContext,
    *,
    control_pool: AsyncPool,
    drop_agent: Callable[[int], None],
    wake_resumed: Callable[[int], object],
    join_session: Callable[[int], Awaitable[None]],
    during_turn: Callable[[], AbstractAsyncContextManager[None]] | None = None,
) -> TurnOutcome:
    pool = ctx.ops_pool
    publisher = ctx.event_publisher
    if pool is None or publisher is None:
        raise RuntimeError("hosted external work needs its inbox and event publisher")
    inputs = ForegroundInput(non_human_wake=True, user_delivery_baseline=None, direct=True)
    previous: InterruptReason | None = None
    turn = 0
    while True:
        try:
            commands = await claim_inbound_batch(
                pool,
                agent_id,
                deliverable_by_harness=True,
                external_delivery_kinds=EXTERNAL_LIFECYCLE_INBOUND_KINDS,
                incarnation=ctx.original_incarnation,
            )
        except RuntimeOwnershipLostError:
            return TurnOutcome(exited=True, crashed=False)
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
            )
        if not await external_foreground_allowed(ctx, agent_id):
            return TurnOutcome(exited=False, crashed=False)
        candidate = await _foreground_input(ctx, agent_id, inputs)
        if candidate is None:
            return TurnOutcome(exited=False, crashed=False, completed_idle=turn > 0)
        inputs = candidate
        turn += 1
        if turn == 1:
            _refresh_handoff(ctx, agent_id)
        with turn_span(agent_id=agent_id, turn=turn):
            try:
                async with during_turn() if during_turn is not None else nullcontext():
                    result = await run_external_turn(inputs, ctx, agent_id, publisher)
            except FatalLLMStreamError as error:
                return _failed_turn(ctx, agent_id, error)
        previous = result.interrupted or previous
        inputs = replace(inputs, harness_inputs=tuple(result.pending_inputs))
