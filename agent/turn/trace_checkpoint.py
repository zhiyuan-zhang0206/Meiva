"""Trace↔checkpoint correlation after each turn (trace v2, an earlier task group C).

Spans are metadata-only; turn content (messages incl. the system prompt)
lives in the agent's checkpoints. `attach_trace_checkpoint_ref` stamps the
root span (still current — the caller runs inside `turn_span`) with
`meiva.checkpoint_id=<checkpoint_id>` right after the turn's ainvoke commits
its checkpoint, so any OTel viewer can jump from a trace to its checkpoint.
It is best-effort since #1964: the root is ended at turn start, so the
attribute only lands while recording — production roots are already ended
and skip it silently.

Failure-tolerant by design: any failure (span context invalid, checkpoint
not yet readable) just loses that one turn's link — tracing and
checkpointing themselves are never on this path.

"""

from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from agent.state import BaseAgentState
from base.agents.context import MeivaContext
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.log import logger


async def attach_trace_checkpoint_ref(
    graph: CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState],
    ctx: MeivaContext,
    agent_id: int,
) -> None:
    """Correlate the just-finished turn's OTel trace with the checkpoint it
    committed. See the module docstring for the link and the
    failure-tolerance contract. `ctx` is part of the hook's signature; the link needs only the
    graph.
    """
    del ctx
    from opentelemetry import trace as otel_trace

    span = otel_trace.get_current_span()
    span_ctx = span.get_span_context()
    if not span_ctx.is_valid:
        return
    config: RunnableConfig = {"configurable": {"thread_id": str(agent_id)}}
    try:
        state = await graph.aget_state(config)
        # meiva:note
        # The configured state carries `Any` values; read the one key this linker uses as `object`
        # and narrow it here, so an id of another type is refused at the read instead of being
        # stamped into the span.
        configurable = object_mapping(state.config).get("configurable")
        if not is_object_dict(configurable):
            return
        checkpoint_id = configurable.get("checkpoint_id")
        if not isinstance(checkpoint_id, str):
            return
    except Exception:
        # A fresh thread yields an empty snapshot (handled above); a raise is a checkpoint
        # read failure. The next turn's commit will carry the link.
        logger.opt(exception=True).warning(
            "trace checkpoint link skipped: reading the agent's checkpoint failed",
            agent_id=agent_id,
        )
        return
    if span.is_recording():
        span.set_attribute("meiva.checkpoint_id", checkpoint_id)
