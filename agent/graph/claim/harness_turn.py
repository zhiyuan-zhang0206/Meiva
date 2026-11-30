from __future__ import annotations

from typing import Literal

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from agent import state as _state
from agent.graph.interrupt import interrupt_halt
from agent.graph.node_log import StallConfig, node_lifecycle
from agent.nodes import CLAIM, HARNESS_TURN
from agent.runtime.external.harness_interrupt import HarnessTimeline
from agent.runtime.external.session import run_external_turn
from agent.runtime.external.turn_input import ForegroundInput
from base.agents.context import MeivaContext, agent_id_from_config
from base.events.live.publisher import AgentEventPublisher

HarnessGoto = Literal["claim"]


# meiva:link agent/graph/docs/harness-turn.md
async def harness_turn_node(
    state: _state.AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
) -> Command[HarnessGoto]:
    ctx = runtime.context
    event_publisher = ctx.event_publisher
    assert event_publisher is not None, "harness_turn requires ctx.event_publisher"  # noqa: S101
    agent_id = agent_id_from_config(config)
    async with node_lifecycle(
        HARNESS_TURN,
        messages=state.messages,
        event_publisher=event_publisher,
        agent_id=agent_id,
        turn_progress=ctx.turn_progress,
        stall=StallConfig(ctx.require_agent().read("agent", "node_stall_dump_seconds")),
        timeline_inputs=ctx.timestamp_policy(),
        timeline_limit=ctx.require_agent().read("display", "timeline_default_limit"),
        publish_timeline=False,
    ):
        return await run_harness_turn(state, ctx, agent_id, event_publisher)


async def run_harness_turn(
    state: _state.AgentState,
    ctx: MeivaContext,
    agent_id: int,
    event_publisher: AgentEventPublisher,
    *,
    timeline: HarnessTimeline | None = None,
) -> Command[HarnessGoto]:
    result = await run_external_turn(
        ForegroundInput(
            state.non_human_wake,
            state.user_delivery_baseline,
            harness_inputs=tuple(state.harness_inputs),
        ),
        ctx,
        agent_id,
        event_publisher,
        timeline=timeline,
    )
    update: dict[str, object] = {
        "halted": True,
        "harness_inputs": result.pending_inputs,
        "harness_view": [],
    }
    if state.non_human_wake and not result.non_human_wake:
        update["non_human_wake"] = False
    if result.interrupted is not None:
        update.update(interrupt_halt(result.interrupted))
    return Command[HarnessGoto](update=update, goto=CLAIM)
