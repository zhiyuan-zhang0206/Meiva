"""Shared graph invocation configuration."""

from __future__ import annotations

from langchain_core.runnables import RunnableConfig

from base.native_process.runtime_incarnation import RuntimeIncarnation
from meiva_harness.agent.checkpoint import CHECKPOINT_INTERVAL_KEY
from meiva_harness.agent.runtime.meiva_harness.checkpoint_messages import (
    bind_checkpoint_incarnation,
)

# LangGraph recursion_limit defaults to 25 — far too low for this graph even
# per-turn: one invocation is one TURN, and a turn is a whole work bout (the
# claim → llm → exec cycle repeats until the agent halts), which can run for
# days. `int` has no inf; 2**31-1 keeps the rail effectively unbounded. The
# spec calls this `recursion_limit=∞` ("widest possible runaway protection
# rail").
_RECURSION_LIMIT_INF = 2**31 - 1


def graph_config(
    agent_id: int,
    tags: list[str],
    metadata: dict[str, object],
    checkpoint_interval: int,
    *,
    incarnation: RuntimeIncarnation | None = None,
) -> RunnableConfig:
    """LangGraph invoke config: thread_id + the turn's checkpoint interval + infinite recursion
    limit + the trace fields (run_name / metadata / tags) for backend filtering."""
    config: RunnableConfig = {
        "configurable": {"thread_id": str(agent_id), CHECKPOINT_INTERVAL_KEY: checkpoint_interval},
        "recursion_limit": _RECURSION_LIMIT_INF,
        "run_name": f"meiva-agent-{agent_id}",
        "metadata": metadata,
        "tags": tags,
    }
    return bind_checkpoint_incarnation(config, incarnation)
