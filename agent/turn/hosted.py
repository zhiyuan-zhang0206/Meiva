from functools import partial

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from agent.checkpoint import AgentGraph
from agent.graph.node_log import flush_node_exit_aggregate
from agent.runtime.native.graph_hooks import CompleteAbort
from agent.runtime.native.session import TurnCheckpoints
from agent.runtime.native.turn import native_checkpoint_config
from agent.runtime.native_contract import NativeCompletion
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import recovery_reconstruction_scope
from base.lm.harness import format_fatal_reason

from .runloop import (
    PendingTurnFailure,
    emit_error_event,
    graph_config,
    is_settled_invocation_abort,
    publish_turn_failure,
    settle_turn_failure,
)
from .trace_checkpoint import attach_trace_checkpoint_ref


class _HostedGraphHooks:
    emit_error = staticmethod(emit_error_event)
    is_settled_abort = staticmethod(is_settled_invocation_abort)
    flush_node_logs = staticmethod(flush_node_exit_aggregate)
    link_trace = staticmethod(attach_trace_checkpoint_ref)

    def configure(self, agent_id: int, ctx: MeivaContext) -> RunnableConfig:
        return graph_config(
            agent_id,
            ["meiva", f"agent-{agent_id}", "hosted"],
            {"agent_id": agent_id, "hosted": True},
            ctx.require_agent().kernel.checkpoint_interval,
            incarnation=ctx.original_incarnation,
        )

    def prepare_abort(
        self,
        error: Exception,
        graph: AgentGraph,
        saver: object,
        agent_id: int,
        ctx: MeivaContext,
        config: RunnableConfig,
    ) -> CompleteAbort | None:
        pending = PendingTurnFailure.from_invocation_error(error)
        if pending is None:
            return None
        return partial(reconcile_failure, graph, saver, agent_id, ctx, config, pending)


HOSTED_GRAPH_HOOKS = _HostedGraphHooks()


def native_runtime_factory(saver: AsyncPostgresSaver, graph: AgentGraph) -> TurnCheckpoints:
    return TurnCheckpoints(
        saver,
        graph,
        HOSTED_GRAPH_HOOKS,
        open_read_scope=partial(recovery_reconstruction_scope, saver),
    )


async def reconcile_failure(
    graph: AgentGraph,
    saver: object,
    agent_id: int,
    ctx: MeivaContext,
    config: RunnableConfig,
    pending: PendingTurnFailure,
    *,
    planned_stop: bool,
) -> NativeCompletion:
    config = native_checkpoint_config(config) if ctx.native_turn else config
    await settle_turn_failure(
        graph,
        saver,
        config,
        ctx,
        agent_id,
        pending,
        planned_stop=planned_stop,
    )
    await attach_trace_checkpoint_ref(graph, ctx, agent_id)
    return NativeCompletion(
        aborted=True,
        crashed=pending.marks_crash,
        fatal_reason=format_fatal_reason(pending.error) if pending.marks_crash else None,
        failure_report=(
            partial(publish_turn_failure, pending, ctx.require_bus()) if pending.errors else None
        ),
    )
