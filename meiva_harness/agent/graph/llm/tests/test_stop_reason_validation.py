from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.messages.tool import tool_call_chunk

from base.paths import meiva_home
from meiva_harness.agent.graph.llm_stream.chunk import assemble_final_message, validate_stop_reason
from meiva_harness.agent.llm.errors import (
    LLMStreamCorruptedError,
    LLMStreamTruncatedError,
    LLMStreamUnexpectedStopReasonError,
)
from meiva_harness.lm.providers.registry import build_model_catalog


def test_validate_raises_on_max_tokens() -> None:
    msg = AIMessage(
        content="", response_metadata={"model_provider": "anthropic", "stop_reason": "max_tokens"}
    )
    with pytest.raises(LLMStreamTruncatedError, match=r"max_tokens.*output_tokens=0") as exc_info:
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))
    assert exc_info.value.stop_reason == "max_tokens"
    assert exc_info.value.output_tokens == 0


def test_validate_raises_on_missing_stop_reason() -> None:
    msg_empty = AIMessage(content="ok", response_metadata={"model_provider": "anthropic"})
    with pytest.raises(LLMStreamCorruptedError):
        validate_stop_reason(msg_empty, catalog=build_model_catalog(home=meiva_home()))
    msg_missing = AIMessage(
        content="ok", response_metadata={"model_provider": "anthropic", "stop_reason": None}
    )
    with pytest.raises(LLMStreamCorruptedError):
        validate_stop_reason(msg_missing, catalog=build_model_catalog(home=meiva_home()))


def test_validate_passes_on_refusal() -> None:
    msg = AIMessage(
        content="I'm sorry, I can't help with that.",
        response_metadata={"model_provider": "anthropic", "stop_reason": "refusal"},
    )
    validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


def test_validate_raises_on_tool_use_without_tool_calls() -> None:
    msg = AIMessage(
        content="", response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"}
    )
    with pytest.raises(LLMStreamCorruptedError, match=r"tool_use.*tool_calls"):
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


@pytest.mark.parametrize("beside", [0, 1], ids=["alone", "beside a valid call"])
def test_a_tool_call_that_cannot_be_parsed_is_corrupt_whatever_the_reason(beside: int) -> None:
    valid = tool_call_chunk(name="execute_code", args='{"code": "x"}', id="call_0", index=0)
    broken = tool_call_chunk(name="execute_code", args="not json", id="call_1", index=1)
    chunk = AIMessageChunk(
        content="",
        tool_call_chunks=[*([valid] * beside), broken],
        response_metadata={"model_provider": "openai", "status": "completed"},
    )
    with pytest.raises(LLMStreamCorruptedError, match="execute_code"):
        assemble_final_message([chunk], catalog=build_model_catalog(home=meiva_home()))


def test_validate_passes_on_tool_use_with_tool_calls() -> None:
    msg = AIMessage(
        content=[],
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        tool_calls=[{"name": "execute_code", "args": {"code": "x"}, "id": "call_1"}],
    )
    validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


def test_validate_raises_on_unknown_stop_reason() -> None:
    msg = AIMessage(
        content="",
        response_metadata={"model_provider": "anthropic", "stop_reason": "future_value_xyz"},
    )
    with pytest.raises(LLMStreamUnexpectedStopReasonError, match=r"future_value_xyz"):
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


def test_gemini_max_tokens_truncated() -> None:
    msg = AIMessage(
        content="",
        response_metadata={"model_provider": "google_genai", "finish_reason": "MAX_TOKENS"},
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    with pytest.raises(LLMStreamTruncatedError):
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


def test_a_whole_reply_without_usage_is_kept_and_a_cut_one_is_not() -> None:
    catalog = build_model_catalog(home=meiva_home())
    whole = {"model_provider": "openai", "finish_reason": "stop"}
    reply = assemble_final_message(
        [AIMessageChunk(content="hello", response_metadata=whole)], catalog=catalog
    )
    assert (reply.text, reply.usage_metadata) == ("hello", None)
    with pytest.raises(LLMStreamCorruptedError, match="terminal reason missing"):
        assemble_final_message(
            [AIMessageChunk(content="hel", response_metadata={"model_provider": "openai"})],
            catalog=catalog,
        )
