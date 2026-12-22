from __future__ import annotations

from langgraph.graph.state import CompiledStateGraph

from meiva.support.context import MeivaContext
from meiva_harness.agent.state import BaseAgentState

__all__ = ["AgentGraph"]

AgentGraph = CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState]
