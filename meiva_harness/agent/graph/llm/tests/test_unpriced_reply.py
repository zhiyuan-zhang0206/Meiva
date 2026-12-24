"""A reply whose usage cannot be priced is still the turn's reply."""

import random
from typing import cast

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage, UsageMetadata

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.log.tests.log_records import LogRecords
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import (
    ScriptedModel,
    command_messages,
    llm_runtime,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog

_COUNTS = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}


@pytest.mark.parametrize(
    ("model", "details", "cause"),
    [
        ("claude-opus-5-5", {"cache_read": 101}, "bad_usage"),
        ("claude-opus-5-5", {"cache_creation": 50, "ephemeral_5m_input_tokens": 30}, "bad_usage"),
        ("claude-opus-5-5", {"cache_creation": -1}, "bad_usage"),
        ("claude-opus-5-5-fast", {}, "unknown_service"),
    ],
)
async def test_a_reply_with_unpriceable_usage_is_kept(
    model: str,
    details: dict[str, int],
    cause: str,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    chunk = AIMessageChunk(
        content="the paid answer",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        usage_metadata=cast(UsageMetadata, {**_COUNTS, "input_token_details": details}),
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
    assert warning["usage"] == chunk.usage_metadata


async def test_a_whole_reply_without_usage_is_kept_and_booked_unpriced(
    model_catalog: ModelCatalog, loguru_records: LogRecords
) -> None:
    chunk = AIMessageChunk(
        content="the paid answer",
        response_metadata={"model_provider": "openai", "finish_reason": "stop"},
    )
    result = await llm_node(
        AgentState(messages=[HumanMessage(content="hi")], halted=False),
        llm_runtime(ScriptedModel(scripts=[[chunk]]), model_catalog=model_catalog),
        {"configurable": {"thread_id": "1"}},
        rng=random.Random(0),  # noqa: S311
    )
    assert command_messages(result)[0].text.endswith("the paid answer")
    [row] = loguru_records.extras(event="llm_usage")
    assert (row["unpriced"], row["unpriced_cause"]) == (1, "no_usage")
