# meiva:note
# `langchain-google-genai` returns a Gemini-3+ response as content blocks: a
# thought part becomes {"type": "thinking", "thinking": ...}, a text part
# {"type": "text", "text": ...}, and a function call a normalized tool call.
# These hand-built fixtures (no live API call) pin that a real turn keeps its
# text and its tool call through chunk folding instead of becoming an empty
# message.
# meiva:link meiva_harness/agent/graph/llm/docs/llm.md
from __future__ import annotations

from langchain_core.messages import AIMessage, AIMessageChunk

from base.lm.usage.reading import UsageReading
from base.paths import meiva_home
from meiva_harness.agent.graph.llm_stream.chunk import fold_chunks, validate_stop_reason
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.usage_reading import reading_kwargs

_STOP = {"model_provider": "google_genai", "finish_reason": "STOP"}
_USAGE = UsageReading(19065, 560)


def _fold(chunks: list[AIMessageChunk]) -> AIMessage:
    reply = fold_chunks(chunks)
    validate_stop_reason(reply, catalog=build_model_catalog(home=meiva_home()))
    return reply


def test_text_and_tool_call_in_one_turn_keep_both() -> None:
    final = _fold(
        [
            AIMessageChunk(content=[{"type": "thinking", "thinking": "read the file", "index": 0}]),
            AIMessageChunk(content=[{"type": "text", "text": "Reading AGENTS.md.", "index": 1}]),
            AIMessageChunk(
                content=[],
                tool_call_chunks=[
                    {
                        "name": "execute_code",
                        "args": '{"code": "print(1)"}',
                        "id": "call_1",
                        "index": 0,
                    }
                ],
                response_metadata=dict(_STOP),
                additional_kwargs=reading_kwargs(_USAGE),
            ),
        ]
    )

    assert final.text == "Reading AGENTS.md."
    assert [call["name"] for call in final.tool_calls] == ["execute_code"]
    assert final.tool_calls[0]["args"] == {"code": "print(1)"}
