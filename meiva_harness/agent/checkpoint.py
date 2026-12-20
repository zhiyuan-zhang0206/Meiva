from __future__ import annotations

from collections.abc import Awaitable

from langgraph.graph.state import CompiledStateGraph

from base.native_process.runtime_incarnation import RuntimeIncarnation
from meiva.support.context import MeivaContext
from meiva_harness.agent.state import BaseAgentState

__all__ = ["CHECKPOINT_INTERVAL_KEY", "AgentGraph", "flush_checkpoint"]

AgentGraph = CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState]

# meiva:note
# The turn's own checkpoint interval rides the graph's invoke config under this key: LangGraph
# hands that config to every checkpoint write of the run, and the `__` prefix keeps it out of the
# checkpoint metadata the saver derives from the config. A Meiva Harness settlement forces it to 1.
CHECKPOINT_INTERVAL_KEY = "__meiva_checkpoint_interval"


# meiva:note
# Flush the optional buffered saver without probing dynamic attributes.
async def flush_checkpoint(
    checkpointer: object, agent_id: int, *, incarnation: RuntimeIncarnation | None = None
) -> None:
    attributes: dict[str, object] = getattr(checkpointer, "__dict__", {})
    flush = attributes.get("_meiva_nstep_flush")
    if callable(flush):
        pending = (
            flush(str(agent_id), incarnation) if incarnation is not None else flush(str(agent_id))
        )
        if isinstance(pending, Awaitable):
            await pending
