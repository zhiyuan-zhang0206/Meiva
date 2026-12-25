# meiva:note
# 161 / 165 incident: when DeepSeek service degraded, the stream started but never returned another chunk; the default anthropic SDK 600s overall timeout was the only safety net, leaving the agent silently stuck for 4-10 minutes; turn_end ok=False never even fired, so the frontend saw neither a stream nor an error. Fix: bound the model's `__anext__` with an owned `asyncio.timeout` (the agent's TTFT, inter-chunk and total bounds) that raises `LLMStreamStallTimeoutError`, so the failure is a logged turn end with a traceback.
from __future__ import annotations

import time
from collections.abc import Mapping

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig

from base.host.env.tests.configuration import defaults, fixture_slices
from meiva_harness.agent.graph.llm._backoff import Attempt
from meiva_harness.agent.graph.llm._stream import consume_llm
from meiva_harness.agent.graph.llm.node import llm_attempt
from meiva_harness.agent.graph.llm.tests.llm_support import (
    NodeCommand,
    ScriptedModel,
    StubHandler,
    llm_runtime,
)
from meiva_harness.agent.llm.errors import LLMStreamStallTimeoutError
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog

_CONFIG: RunnableConfig = {"configurable": {"thread_id": "7"}}
_STATE = AgentState(messages=[HumanMessage(content="hi")], halted=False)


async def _one_try(
    model: ScriptedModel,
    pins: Mapping[str, object],
    model_catalog: ModelCatalog,
) -> NodeCommand:
    runtime = llm_runtime(model, model_catalog=model_catalog, pins=pins)
    return await llm_attempt(_STATE, runtime, _CONFIG, Attempt(1, time.time()))


async def test_stall_at_ttft_raises_with_ttft_marker(model_catalog: ModelCatalog) -> None:
    model = ScriptedModel(scripts=[["hang"]])

    with pytest.raises(LLMStreamStallTimeoutError, match=r"stream stalled.*TTFT"):
        await _one_try(model, {"llm_stream_ttft_timeout_seconds": 0.05}, model_catalog)


# meiva:note
# A drip-fed stream cannot evade the per-attempt total-duration ceiling, and no second request follows it.
async def test_total_timeout_ends_the_original_request_while_chunks_keep_arriving(
    model_catalog: ModelCatalog,
) -> None:
    drip = [step for _ in range(40) for step in (AIMessageChunk(content="drip"), 0.05)]
    chunks: list[AIMessageChunk] = []

    with pytest.raises(LLMStreamStallTimeoutError, match="total duration"):
        await consume_llm(
            ScriptedModel(scripts=[drip]),
            [],
            chunks=chunks,
            handler=StubHandler(),
            agent=fixture_slices(
                default_reader=defaults(
                    lm__llm_stream_total_timeout_seconds=0.12,
                    lm__llm_stream_ttft_timeout_seconds=10.0,
                    lm__llm_stream_inter_chunk_timeout_seconds=10.0,
                )
            ),
            catalog=model_catalog,
        )

    assert 0 < len(chunks) < 40
