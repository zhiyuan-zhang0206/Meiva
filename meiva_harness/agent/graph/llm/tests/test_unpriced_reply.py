"""A reply whose usage cannot be priced is still the turn's reply."""

import random

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import (
    ScriptedModel,
    command_messages,
    llm_runtime,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage_reading import reading_kwargs, usage_record


@pytest.mark.parametrize(
    ("model", "reading", "cause"),
    [
        ("claude-opus-5-5", Unpriced("bad_usage", "contradictory token counts"), "bad_usage"),
        ("claude-opus-5-5-fast", UsageReading(100, 10), "unknown_service"),
    ],
)
async def test_a_reply_with_unpriceable_usage_is_kept(
    model: str,
    reading: UsageReading | Unpriced,
    cause: str,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    chunk = AIMessageChunk(
        content="the paid answer",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        additional_kwargs=reading_kwargs(reading),
    )
    result = await llm_node(
        AgentState(messages=[HumanMessage(content="hi")], halted=False),
        llm_runtime(
            ScriptedModel(scripts=[[chunk]]),
            model_catalog=model_catalog,
            pins={"llm_model": model},
        ),
        {"configurable": {"thread_id": "1"}},
        rng=random.Random(0),  # noqa: S311
    )

    reply = command_messages(result)[0]
    assert reply.text.endswith("the paid answer")
    stamped = object_mapping(reply.additional_kwargs).get("meiva_usage")
    assert is_object_dict(stamped)
    assert (stamped["unpriced"], stamped["unpriced_cause"]) == (1, cause)
    assert "cost_usd" not in stamped
    [warning] = loguru_records.extras(event="llm_usage_unpriced", level="WARNING")
    assert warning["cause"] == cause
    assert warning["usage"] == usage_record(chunk)
