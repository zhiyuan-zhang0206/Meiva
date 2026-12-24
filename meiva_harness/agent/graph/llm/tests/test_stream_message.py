# meiva:note
# A streamed call outside the turn loop (the compaction summary) is bounded by stalls, not by a wall-clock total.

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel, end_turn_chunk
from meiva_harness.agent.graph.llm_stream.stream import stream_message
from meiva_harness.agent.llm.errors import LLMStreamStallTimeoutError, LLMStreamTruncatedError
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage_reading import reading_kwargs, usage_of

_STAGE_SECONDS = 0.3
_GAP_SECONDS = 0.1


def _agent() -> AgentSlices:
    return fixture_slices(
        default_reader=defaults(
            lm__llm_stream_ttft_timeout_seconds=_STAGE_SECONDS,
            lm__llm_stream_inter_chunk_timeout_seconds=_STAGE_SECONDS,
        )
    )


async def _unbooked(_reply: AIMessage) -> None:
    pass


# meiva:note
# Twenty chunks over twice the stage bound in all: every gap is healthy, so the call is not cut, and the chunks are folded into the one message the caller reads.
async def test_a_summary_that_keeps_arriving_outlasts_the_stage_bounds(
    model_catalog: ModelCatalog,
) -> None:
    drip = [step for i in range(20) for step in (_GAP_SECONDS, AIMessageChunk(content=f"{i} "))]
    model = ScriptedModel(scripts=[[*drip, end_turn_chunk("done")]])

    message = await stream_message(
        model,
        [HumanMessage(content="history")],
        agent=_agent(),
        catalog=model_catalog,
        book=_unbooked,
    )

    assert message.text == "".join(f"{i} " for i in range(20)) + "done"
    assert usage_of(message) == UsageReading(1, 1)


async def test_a_summary_that_stops_midway_fails_as_a_stall(model_catalog: ModelCatalog) -> None:
    model = ScriptedModel(
        scripts=[[AIMessageChunk(content="a"), AIMessageChunk(content="b"), "hang"]]
    )

    booked: list[AIMessage] = []

    async def book(reply: AIMessage) -> None:
        booked.append(reply)

    with pytest.raises(LLMStreamStallTimeoutError, match="mid-stream after 2 chunks"):
        await stream_message(
            model,
            [HumanMessage(content="history")],
            agent=_agent(),
            catalog=model_catalog,
            book=book,
        )
    [reading] = [usage_of(reply) for reply in booked]
    assert isinstance(reading, Unpriced)
    assert reading.cause == "interrupted"


# meiva:note
# A summary cut off by the output limit is rejected by the same terminal-reason validation a turn applies, not folded into the history as if it were complete.
async def test_a_summary_cut_off_by_the_output_limit_is_a_failure(
    model_catalog: ModelCatalog,
) -> None:
    cut_off = AIMessageChunk(
        content="half a summ",
        response_metadata={"model_provider": "anthropic", "stop_reason": "max_tokens"},
        additional_kwargs=reading_kwargs(UsageReading(1, 4)),
    )
    model = ScriptedModel(scripts=[[cut_off]])

    with pytest.raises(LLMStreamTruncatedError):
        await stream_message(
            model,
            [HumanMessage(content="history")],
            agent=_agent(),
            catalog=model_catalog,
            book=_unbooked,
        )
