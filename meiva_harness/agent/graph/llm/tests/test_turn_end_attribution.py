from __future__ import annotations

import time

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig

from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph.llm._backoff import Attempt
from meiva_harness.agent.graph.llm.node import llm_attempt
from meiva_harness.agent.graph.llm.tests.llm_support import (
    ScriptedModel,
    llm_runtime,
    tool_call_chunk,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog

_CONFIG: RunnableConfig = {"configurable": {"thread_id": "1"}}
_STATE = AgentState(messages=[HumanMessage(content="hi")], halted=False)


# meiva:note
# A tool call keeps the turn going, so that attempt emits its own record — the halt record
# is the turn boundary's (meiva_harness/agent/graph/claim/turn_end.py), which stamps the same agent id.
async def test_turn_end_records_carry_the_owning_agent(
    loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    model = ScriptedModel(scripts=[[tool_call_chunk()]])

    result = await llm_attempt(
        _STATE,
        llm_runtime(model, model_catalog=model_catalog),
        _CONFIG,
        Attempt(1, time.time()),
    )
    assert result is not None

    records = loguru_records.events("turn_end")
    assert len(records) == 1
    assert records[0]["extra"]["ok"] is True
    assert records[0]["extra"]["agent_id"] == agent_uuid(1)


async def test_turn_end_failure_records_carry_the_owning_agent(
    loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    model = ScriptedModel(scripts=[[RuntimeError("simulated provider failure")]])

    with pytest.raises(RuntimeError, match="simulated provider failure"):
        await llm_attempt(
            _STATE,
            llm_runtime(model, model_catalog=model_catalog),
            _CONFIG,
            Attempt(1, time.time()),
        )

    records = loguru_records.events("turn_end")
    assert len(records) == 1
    assert records[0]["extra"]["ok"] is False
    assert records[0]["extra"]["agent_id"] == agent_uuid(1)


async def test_halt_record_carries_the_owning_agent(
    loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    empty = AIMessageChunk(
        content="",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        usage_metadata={"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
    )
    model = ScriptedModel(scripts=[[empty]])

    result = await llm_attempt(
        _STATE,
        llm_runtime(model, model_catalog=model_catalog),
        _CONFIG,
        Attempt(1, time.time()),
    )
    assert result is not None

    records = loguru_records.events("halt")
    assert len(records) == 1
    assert records[0]["extra"]["agent_id"] == agent_uuid(1)
