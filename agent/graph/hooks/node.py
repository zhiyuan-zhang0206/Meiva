# meiva:note
# `agent.hooks.make_hook_runner` knows how to run a hook list at one graph edge and nothing about the graph. A container node is part of the graph, so its death observability matches claim, llm and exec: `node_lifecycle` wraps each pass with enter/exit events and publishes a timeline snapshot on enter. `hook_name` matches the NodeName (before_turn) and is used directly as the node name to emit.
# meiva:link agent/hooks/docs/hooks.md

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from agent import state as _state
from agent.graph._shared import require_native_harness
from agent.graph.node_log import StallConfig, node_lifecycle
from agent.hooks import HookName, make_hook_runner
from agent.nodes import NodeName
from base.agents.context import MeivaContext, agent_id_from_config
from base.packages.plugins.extensions import GraphHook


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
        require_native_harness(runtime.context.harness)
        event_publisher = runtime.context.event_publisher
        assert event_publisher is not None, (  # noqa: S101
            f"hook runner ({hook_name}) requires ctx.event_publisher"
        )
        async with node_lifecycle(
            hook_name,
            messages=state.messages,
            event_publisher=event_publisher,
            agent_id=agent_id_from_config(config),
            turn_progress=runtime.context.turn_progress,
            stall=StallConfig(
                runtime.context.require_agent().read("agent", "node_stall_dump_seconds")
            ),
            timeline_inputs=runtime.context.timestamp_policy(),
            timeline_limit=runtime.context.require_agent().read(
                "display", "timeline_default_limit"
            ),
            publish_timeline=True,
            epoch_slice=runtime.context.native_epoch_slice,
            native_turn=runtime.context.native_turn,
            context_version=state.compact.version,
        ):
            return await runner(state, runtime, config)

    return run
