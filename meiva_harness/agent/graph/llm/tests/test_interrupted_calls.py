"""A call that ended early after its first chunk was most likely charged for: one unpriced record."""

import asyncio
import random
from dataclasses import replace

import pytest
from langchain_core.exceptions import ModelConnectionError
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langgraph.runtime import Runtime

from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import ScriptedStops
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import (
    NodeCommand,
    ScriptedModel,
    Step,
    end_turn_chunk,
    llm_runtime,
)
from meiva_harness.agent.graph.llm_stream.stream import settle_stream
from meiva_harness.agent.llm.errors import LLMStreamStallTimeoutError
from meiva_harness.agent.state import AgentState
from meiva_harness.context.turn.resources import HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.context.turn.tests.fixtures import hosted_resources as hosted_resources
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage_reading import usage_of

_STOPPED = AIMessageChunk(
    content="whole text", response_metadata={"model_provider": "openai", "finish_reason": "stop"}
)
_LOST = ModelConnectionError("connection lost")


async def _turn(runtime: Runtime[HarnessContext]) -> NodeCommand:
    return await llm_node(
        AgentState(messages=[HumanMessage(content="hi")], halted=False),
        runtime,
        {"configurable": {"thread_id": "1"}},
        rng=random.Random(0),  # noqa: S311
    )


def _causes(records: LogRecords) -> list[object]:
    return [row.get("unpriced_cause") for row in records.extras(event="llm_usage")]


@pytest.mark.parametrize(
    ("script", "failure", "booked"),
    [
        ([AIMessageChunk(content="par"), _LOST], ModelConnectionError, ["interrupted"]),
        ([_STOPPED, _LOST], ModelConnectionError, ["interrupted"]),
        ([AIMessageChunk(content="par"), "hang"], LLMStreamStallTimeoutError, ["interrupted"]),
        ([_LOST], ModelConnectionError, []),
        (["hang"], LLMStreamStallTimeoutError, []),
    ],
    ids=["mid-stream", "after the stop reason", "stall", "refused", "never answered"],
)
async def test_a_stream_that_fails_is_booked_only_after_its_first_chunk(
    script: list[Step],
    failure: type[Exception],
    booked: list[str],
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    pins = {
        "llm_retry_max_attempts": 1,
        "llm_stream_ttft_timeout_seconds": 0.05,
        "llm_stream_inter_chunk_timeout_seconds": 0.05,
    }
    model = ScriptedModel(scripts=[script])
    with pytest.raises(failure):
        await _turn(llm_runtime(model, model_catalog=model_catalog, pins=pins))
    assert _causes(loguru_records) == booked


async def test_each_try_of_a_retried_call_is_booked(
    model_catalog: ModelCatalog, loguru_records: LogRecords
) -> None:
    model = ScriptedModel(scripts=[[AIMessageChunk(content="par"), _LOST], [end_turn_chunk()]])
    pins = {"llm_retry_initial_interval_seconds": 0.01, "llm_retry_max_interval_seconds": 0.01}
    await _turn(llm_runtime(model, model_catalog=model_catalog, pins=pins))
    assert _causes(loguru_records) == ["interrupted", None]


async def test_a_reply_the_user_stopped_is_booked_once(
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
    hosted_resources: HostedTurnResources,
) -> None:
    stops = ScriptedStops(1)
    model = ScriptedModel(scripts=[[AIMessageChunk(content="par"), "hang"]])
    begun = asyncio.Event()

    def observe(_id: str, _message: AIMessage) -> None:
        begun.set()

    context = llm_runtime(model, model_catalog=model_catalog).context
    runtime = Runtime(
        context=replace(
            context,
            hosted_resources=stops.bind(hosted_resources),
            observe_message=observe,
        )
    )
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        turn = tasks.create_task(_turn(runtime))
        await begun.wait()
        stops.queue("interrupt")
    assert turn.result().update == {"halted": True}
    assert _causes(loguru_records) == ["interrupted"]


async def test_a_stop_while_the_reply_is_booked_neither_loses_nor_repeats_the_record(
    model_catalog: ModelCatalog,
) -> None:
    booking, release = asyncio.Event(), asyncio.Event()
    booked: list[AIMessage] = []

    async def book(reply: AIMessage) -> None:
        booking.set()
        await release.wait()
        booked.append(reply)

    async def ended() -> None:
        pass

    settling = asyncio.create_task(
        settle_stream(ended(), [end_turn_chunk()], book=book, catalog=model_catalog)
    )
    await booking.wait()
    settling.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await settling
    assert [usage_of(reply) for reply in booked] == [UsageReading(1, 1)]
