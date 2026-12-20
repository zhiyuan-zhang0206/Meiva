# meiva:note
# `meiva_harness.agent.hooks.make_hook_runner` knows how to run a hook list at one graph edge and nothing about the graph. A container node is part of the graph, so its death observability matches claim, llm and exec: `node_lifecycle` wraps each pass with enter/exit events and publishes a timeline snapshot on enter. `hook_name` matches the NodeName (before_turn) and is used directly as the node name to emit.
# meiva:link meiva_harness/agent/hooks/docs/hooks.md

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from meiva.support.context import MeivaContext, agent_id_from_config
from meiva.support.context.extensions import GraphHook
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph._shared import require_meiva_harness
from meiva_harness.agent.graph.node_log import StallConfig, node_lifecycle
from meiva_harness.agent.hooks import HookName, make_hook_runner
from meiva_harness.agent.nodes import NodeName


def hook_node(
    hook_name: HookName,
    default_next: NodeName | Callable[[_state.AgentState], NodeName],
    hooks: Sequence[tuple[str | None, GraphHook]],
) -> Callable[
    [_state.AgentState, Runtime[MeivaContext], RunnableConfig], Awaitable[Command[NodeName]]
]:
    """A LangGraph node that runs `hooks` at one edge, wrapped in the node lifecycle events."""
    runner = make_hook_runner(hook_name, default_next, hooks)

    async def run(
        state: _state.AgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
    ) -> Command[NodeName]:
        require_meiva_harness(runtime.context.harness)
        async with node_lifecycle(
            hook_name,
            messages=state.messages,
            agent_id=agent_id_from_config(config),
            turn_progress=runtime.context.turn_progress,
            stall=StallConfig(
                runtime.context.require_agent().read("agent", "node_stall_dump_seconds")
            ),
            meiva_harness_turn=runtime.context.meiva_harness_turn,
            context_version=state.compact.version,
        ):
            return await runner(state, runtime, config)

    return run
