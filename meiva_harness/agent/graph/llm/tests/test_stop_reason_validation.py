from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from base.lm.usage.reading import UsageReading
from base.paths import meiva_home
from meiva_harness.agent.graph.llm_stream.chunk import assemble_final_message, validate_stop_reason
from meiva_harness.agent.llm.errors import (
    FatalLLMStreamError,
    LLMStreamCorruptedError,
    LLMStreamTruncatedError,
    LLMStreamUnexpectedStopReasonError,
)
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.usage_reading import reading_kwargs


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
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )
    with pytest.raises(LLMStreamTruncatedError):
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))


def test_assemble_final_message_end_turn_without_usage_raises_corrupted() -> None:
    chunks = [
        AIMessageChunk(
            content="hello",
            response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        )
    ]
    with pytest.raises(
        LLMStreamCorruptedError,
        match=r"final_msg has no usage report.*additional_kwargs=.*response_metadata=.*content_len=5.*tool_calls=0",
    ) as exc_info:
        assemble_final_message(chunks, catalog=build_model_catalog(home=meiva_home()))
    assert isinstance(exc_info.value, FatalLLMStreamError)
