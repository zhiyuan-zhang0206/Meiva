from __future__ import annotations

import random

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from base.log.tests.log_records import LogRecords
from base.tests.langgraph_views import command_update
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import (
    ScriptedModel,
    command_messages,
    end_turn_chunk,
    llm_runtime,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog


# meiva:note
# Provider content shapes must preserve their final message and usage while ending after one request. A seeded jitter generator keeps the node deterministic if its retry path regresses.
@pytest.mark.parametrize(
    "reply",
    [
        end_turn_chunk("", output_tokens=0),
        end_turn_chunk("", output_tokens=211),
        AIMessageChunk(
            content=[{"type": "thinking", "thinking": "Finished.", "signature": "sig"}],
            response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
            usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
        ),
        AIMessageChunk(
            content="",
            additional_kwargs={"reasoning_content": "Finished."},
            response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
            usage_metadata={"input_tokens": 5, "output_tokens": 0, "total_tokens": 5},
        ),
        AIMessageChunk(
            content=[
                {"type": "reasoning", "summary": []},
                {"type": "text", "text": "", "phase": "final_answer"},
            ],
            response_metadata={"model_provider": "openai", "status": "completed"},
            usage_metadata={
                "input_tokens": 56_341,
                "output_tokens": 14,
                "total_tokens": 56_355,
                "output_token_details": {"reasoning": 8},
            },
        ),
    ],
    ids=["empty", "hidden-reasoning", "thinking", "deepseek-reasoning", "openai-empty-final"],
)
async def test_completion_after_tool_result_ends_without_forced_output(
    reply: AIMessageChunk,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    model = ScriptedModel(scripts=[[reply], [end_turn_chunk("must not be requested")]])
    state = AgentState(
        messages=[
            HumanMessage(content="Record the result, then wait quietly."),
            AIMessage(
                content="",
                tool_calls=[{"name": "execute_code", "args": {"code": "print(323)"}, "id": "c1"}],
            ),
            ToolMessage(content="323", tool_call_id="c1"),
        ],
        halted=False,
    )
    result = await llm_node(
        state,
        llm_runtime(model, model_catalog=model_catalog),
        {"configurable": {"thread_id": "1"}},
        rng=random.Random(0),  # noqa: S311
    )
    assert result.goto == "claim"
    assert command_update(result)["halted"] is True
    messages = command_messages(result)
    assert len(messages) == 1
    final = messages[0]
    assert isinstance(final, AIMessage)
    assert final.content == reply.content
    assert final.usage_metadata == reply.usage_metadata
    assert not final.tool_calls
    assert len(model.scripts) == 1
    assert not loguru_records.events("silent_idle")
    assert len(loguru_records.events("llm_usage")) == 1
    assert len(loguru_records.extras(event="halt")) == 1
    assert len(loguru_records.extras(event="halt", level="INFO")) == 1
