# meiva:note
# The llm node's streaming request: the stream observer over the shared stall rules. The deadlines and the chunk consumer are `meiva_harness/agent/graph/llm_stream/stream.py`; this shell stamps latency and decode timing.
from __future__ import annotations

from collections.abc import Callable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, AnyMessage

from base.host.env.agent_slices import AgentSlices
from meiva_harness.agent.graph._callbacks import StreamObserver
from meiva_harness.agent.graph.llm_stream.deadlines import decode_window_ms, milliseconds_between
from meiva_harness.agent.graph.llm_stream.stream import (
    consume_stream_with_stall_timeout,
    stream_bounds,
)
from meiva_harness.agent.llm import execute_code
from meiva_harness.lm.catalog import ModelCatalog


async def consume_llm(
    bound_llm: object,
    messages: list[AnyMessage],
    *,
    chunks: list[AIMessageChunk],
    handler: StreamObserver,
    agent: AgentSlices,
    catalog: ModelCatalog,
) -> tuple[float | None, float | None]:
    """Stream once under owned deadlines; any failure propagates to the node."""
    try:
        return await consume_stream_with_stall_timeout(
            bound_llm.astream(messages).__aiter__(),  # type: ignore[attr-defined]
            chunks=chunks,
            on_chunk=handler.process_chunk,
            bounds=stream_bounds(agent, catalog),
        )
    # meiva:note
    # Keep a single provider failure typed for the node retry classifier; multiple provider failures stay grouped.
    except ExceptionGroup as group:
        if len(group.exceptions) == 1:
            raise group.exceptions[0] from None
        raise


async def stream_llm(
    llm: BaseChatModel,
    messages: list[AnyMessage],
    *,
    chunks: list[AIMessageChunk],
    handler: StreamObserver,
    agent: AgentSlices,
    catalog: ModelCatalog,
    monotonic: Callable[[], float],
) -> None:
    """Bind tools, stream the complete prefix and stamp latency/decode timing.

    Keep the existing SystemMessage byte-stable for provider implicit caching.
    Empty streams have no decode window. A completed stream also closes the observer's last block;
    a cancelled or failed one is discarded whole.
    """
    call_started = monotonic()
    runnable = llm.bind_tools([execute_code])
    first_ts, last_ts = await consume_llm(
        runnable, messages, chunks=chunks, handler=handler, agent=agent, catalog=catalog
    )
    handler.llm_latency_ms = milliseconds_between(call_started, monotonic())
    handler.llm_decode_ms = decode_window_ms(first_ts, last_ts)
    handler.finish()
