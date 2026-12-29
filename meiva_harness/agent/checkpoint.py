from __future__ import annotations

from langgraph.graph.state import CompiledStateGraph

from meiva_harness.agent.state import BaseAgentState
from meiva_harness.context.turn.run import HarnessContext

__all__ = ["AgentGraph"]

AgentGraph = CompiledStateGraph[BaseAgentState, HarnessContext, BaseAgentState, BaseAgentState]
