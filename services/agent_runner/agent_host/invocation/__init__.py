# meiva:note
# Pending invocation state and the host's database-only failure boundary.

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import assert_never

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from loguru import logger

from agent.checkpoint import AgentGraph, flush_checkpoint
from agent.ownership.hosted import LifecycleApplyAttempt
from agent.turn.runloop import PendingTurnFailure, publish_turn_failure, settle_turn_failure
from agent.turn.trace_checkpoint import attach_trace_checkpoint_ref
from base.agents.context import MeivaContext
from base.agents.epochs.model import RecordExtentReader
from base.agents.history.delta_read_compat import seed_latest_checkpoint_messages
from base.api_contracts.agent_contract import ReconstructionScope
from base.db.protocols import AsyncPool
from base.events.live.bus import EventBus
from base.lm.harness import format_fatal_reason
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.db_recovery import database_phase
from services.agent_runner.agent_host.invocation.completion_decisions import (
    ApplyLifecycle,
    CarryOn,
    SettleIdle,
    lifecycle_follow_up,
    plan_completion,
)
from services.agent_runner.agent_host.invocation.native_turn import (
    bind_native_turn as bind_native_turn,
)
from services.agent_runner.agent_host.invocation.native_turn import (
    finish_unwound_native_stop as finish_unwound_native_stop,
)
from services.agent_runner.agent_host.invocation.native_turn import (
    native_checkpoint_config,
)
from services.agent_runner.agent_host.invocation.native_turn import (
    request_stalled_native_stop as request_stalled_native_stop,
)
from services.agent_runner.agent_host.lifecycle.shells import apply_lifecycle_command


# meiva:note
# A scoped read view over the host's original saver and compiled graph, passed through one hosted
# admission as explicit resources.
@dataclass(frozen=True)
class TurnCheckpoints:
    saver: AsyncPostgresSaver
    graph: AgentGraph
    reconstruction: ReconstructionScope[AsyncPostgresSaver] | None = None

    def bind(self, scope: ReconstructionScope[AsyncPostgresSaver] | None) -> TurnCheckpoints:
        if scope is None:
            return self
        reader = scope.reader()
        return TurnCheckpoints(reader, self.graph.copy({"checkpointer": reader}), scope)


# meiva:note
# The completed invocation and its in-process database settlement phase.
class PendingWorkResult:
    def __init__(
        self,
        result: dict[str, object],
        *,
        checkpoint_flushed: bool = False,
        trace_attached: bool = False,
    ) -> None:
        self.result = result
        self.checkpoint_flushed = checkpoint_flushed
        self.trace_attached = trace_attached
        self.lifecycle_attempt = LifecycleApplyAttempt()


@dataclass(frozen=True)
class InvocationHooks:
    drop_agent: Callable[[int], None]
    wake_resumed: Callable[[int], object]
    home: Path
    bus: EventBus | None = None
    read_extent: RecordExtentReader | None = None
    join_session: Callable[[int], Awaitable[None]] | None = None


# meiva:note
# Finish the original abort's durable writes without another invocation. A failed compaction aborts
# the turn but is not a crash: the history is intact and the agent idles for its next inbound, so no
# corpse marker is stamped and the reaper never sees it.
async def finish_pending_failure(
    graph: AgentGraph,
    checkpointer: object,
    agent_id: int,
    ctx: MeivaContext,
    config: RunnableConfig,
    pending: PendingTurnFailure,
    *,
    planned_stop: bool,
) -> TurnOutcome:
    async with database_phase():
        await settle_turn_failure(
            graph,
            checkpointer,
            native_checkpoint_config(config) if ctx.native_turn else config,
            ctx,
            agent_id,
            pending,
            planned_stop=planned_stop,
        )
        await attach_trace_checkpoint_ref(graph, ctx, agent_id)
    fatal_reason = format_fatal_reason(pending.error) if pending.marks_crash else None
    return TurnOutcome(
        exited=False,
        crashed=pending.marks_crash,
        aborted=True,
        failure_report=(
            partial(publish_turn_failure, pending, ctx.require_bus()) if pending.errors else None
        ),
        fatal_reason=fatal_reason,
    )


# meiva:note
# Settle the original completed work through its admission's checkpoint view.
# Correlate the original trace only after its checkpoint is durable.
async def finish_completed_invocation(
    pool: AsyncPool,
    checkpoints: TurnCheckpoints,
    agent_id: int,
    ctx: MeivaContext,
    pending: PendingWorkResult,
    hooks: InvocationHooks,
) -> TurnOutcome | None:
    plan = plan_completion(
        pending.result,
        checkpoint_flushed=pending.checkpoint_flushed,
        trace_attached=pending.trace_attached,
    )
    async with database_phase():
        if plan.flush_checkpoint:
            await flush_checkpoint(
                checkpoints.saver, agent_id, incarnation=ctx.original_incarnation
            )
            pending.checkpoint_flushed = True
        seed_latest_checkpoint_messages(checkpoints.reconstruction, pending.result.get("messages"))
        if plan.attach_trace:
            await attach_trace_checkpoint_ref(checkpoints.graph, ctx, agent_id)
            pending.trace_attached = True
    match plan.then:
        case ApplyLifecycle(resume_turn=resume_turn):
            incarnation = ctx.require_original_incarnation(agent_id)
            hooks.drop_agent(agent_id)
            if hooks.join_session is not None:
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
                    attempt=pending.lifecycle_attempt,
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
        case SettleIdle():
            return TurnOutcome(exited=False, crashed=False, completed_idle=True)
        case CarryOn():
            return None
        case _:
            assert_never(plan.then)
