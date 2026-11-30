# meiva:link services/agent_runner/agent_host/lifecycle/docs/configuration.md

from collections.abc import Awaitable, Callable

from langchain_core.runnables import RunnableConfig

from agent.graph.node_log import flush_node_exit_aggregate
from agent.turn.runloop import PendingTurnFailure, emit_error_event, graph_config
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import (
    recovery_reconstruction_scope,
    retained_reconstruction,
    seed_checkpoint_messages,
)
from base.db.protocols import AsyncPool
from base.telemetry.tracing import turn_span
from services.agent_runner.agent_host.lifecycle.context_driver import drive_context
from services.agent_runner.agent_host.runtime import AgentRuntime, StallTiming, TurnOutcome
from services.agent_runner.agent_host.stall_guard import run_invocation_with_stall_guard

from . import (
    InvocationHooks,
    PendingWorkResult,
    TurnCheckpoints,
    finish_completed_invocation,
    finish_pending_failure,
)


async def drive_native_turns(
    agent_id: int,
    ctx: MeivaContext,
    runtime: AgentRuntime,
    checkpoints: TurnCheckpoints,
    invoke: Callable[[int, MeivaContext, TurnCheckpoints], Awaitable[TurnOutcome]],
) -> TurnOutcome:
    with recovery_reconstruction_scope(checkpoints.saver, str(agent_id)) as reconstruction:
        scoped = checkpoints.bind(reconstruction)
        if runtime.last_reconstruction is not None:
            source, messages = runtime.last_reconstruction
            seed_checkpoint_messages(reconstruction, source, messages)
        outcome = await drive_context(
            agent_id, ctx, lambda aid, context: invoke(aid, context, scoped)
        )
        runtime.last_reconstruction = (
            retained_reconstruction(reconstruction)
            if not outcome.crashed and not outcome.exited
            else None
        )
        return outcome


async def _invoke_once(
    agent_id: int,
    ctx: MeivaContext,
    config: RunnableConfig,
    checkpoints: TurnCheckpoints,
    *,
    timing: StallTiming,
    fresh_input: bool,
) -> dict[str, object] | PendingTurnFailure:
    try:
        return await run_invocation_with_stall_guard(
            checkpoints.graph,
            agent_id,
            ctx,
            config,
            {
                **({"halted": True} if fresh_input else {}),
                "turn_active": False,
                "exit_requested": False,
                "turn_idle": False,
                "restart_requested": False,
                "interrupted_by_restart": False,
            },
            timing=timing,
        )
    except Exception as exc:
        pending = PendingTurnFailure.from_invocation_error(exc)
        if pending is None:
            raise
        return pending


async def invoke_native_turns(
    agent_id: int,
    ctx: MeivaContext,
    *,
    checkpoints: TurnCheckpoints,
    pool: AsyncPool,
    timing: StallTiming,
    planned_stop: Callable[[], bool],
    hooks: InvocationHooks,
) -> TurnOutcome:
    config = graph_config(
        agent_id,
        ["meiva", f"agent-{agent_id}", "hosted"],
        {"agent_id": agent_id, "hosted": True},
        ctx.require_agent().kernel.checkpoint_interval,
        incarnation=ctx.original_incarnation,
    )
    turn = 0
    while True:
        turn += 1
        with turn_span(agent_id=agent_id, turn=turn):
            try:
                prepared = await _invoke_once(
                    agent_id, ctx, config, checkpoints, timing=timing, fresh_input=turn == 1
                )
                if isinstance(prepared, PendingTurnFailure):
                    return await finish_pending_failure(
                        checkpoints.graph,
                        checkpoints.saver,
                        agent_id,
                        ctx,
                        config,
                        prepared,
                        planned_stop=planned_stop(),
                    )
                outcome = await finish_completed_invocation(
                    pool, checkpoints, agent_id, ctx, PendingWorkResult(prepared), hooks
                )
                if outcome is not None:
                    if outcome.completed_idle and turn <= 1:
                        outcome.completed_idle = False
                    return outcome
            except Exception as exc:
                emit_error_event(
                    ctx,
                    agent_id,
                    f"{type(exc).__name__}: {exc}",
                    error_class=type(exc).__name__,
                )
                raise
            finally:
                flush_node_exit_aggregate(agent_id)
