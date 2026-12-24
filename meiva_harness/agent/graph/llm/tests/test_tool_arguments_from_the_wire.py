"""A tool call runs only when its arguments arrived whole.

LangChain closes the brackets and strings that a cut stream left open, so half a program looks like a
valid call. The real provider clients run here, on the frames of a scripted transport. Gemini is not
among them: it sends arguments as an object inside the frame, not as text that can be cut.
"""

import json
import random
from collections.abc import Callable, Mapping

import httpx2 as httpx
import pytest
from anthropic import AsyncAnthropic
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai import ChatOpenAI
from openai import AsyncOpenAI

from base.host.boundary.untyped import object_of
from base.host.env.tests.configuration import model_overrides
from base.log.tests.log_records import LogRecords
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import (
    NodeCommand,
    command_messages,
    llm_runtime,
)
from meiva_harness.agent.llm.errors import LLMStreamCorruptedError
from meiva_harness.agent.nodes import EXEC
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.tests.packages.model_catalog import inert_keys

type Frames = Callable[[str], list[Mapping[str, object]]]


def _chat(arguments: str) -> list[Mapping[str, object]]:
    head = {"id": "c1", "created": 1, "model": "m", "object": "chat.completion.chunk"}
    function = {"name": "execute_code", "arguments": arguments}
    call = {"index": 0, "id": "call_1", "type": "function", "function": function}
    opened = {"index": 0, "delta": {"role": "assistant", "tool_calls": [call]}}
    closed: dict[str, object] = {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
    usage = {"prompt_tokens": 100, "completion_tokens": 10}
    return [
        {**head, "choices": [opened]},
        {**head, "choices": [closed]},
        {**head, "choices": [], "usage": usage},
    ]


def _responses(arguments: str) -> list[Mapping[str, object]]:
    item = {"type": "function_call", "id": "f1", "call_id": "call_1", "name": "execute_code"}
    whole = {**item, "arguments": arguments, "status": "completed"}
    response = {
        "id": "r1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "m",
        "output": [whole],
        "usage": {"input_tokens": 100, "output_tokens": 10},
    }
    delta = {"type": "response.function_call_arguments.delta", "item_id": "f1", "output_index": 0}
    return [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "arguments": ""},
            "sequence_number": 1,
        },
        {**delta, "delta": arguments, "sequence_number": 2},
        {"type": "response.completed", "response": response, "sequence_number": 3},
    ]


def _anthropic(arguments: str) -> list[Mapping[str, object]]:
    message = {"id": "m1", "type": "message", "role": "assistant", "model": "m"}
    nothing: list[object] = []
    begun = {"input_tokens": 100, "output_tokens": 1}
    block: dict[str, object] = {
        "type": "tool_use",
        "id": "call_1",
        "name": "execute_code",
        "input": {},
    }
    delta = {"type": "input_json_delta", "partial_json": arguments}
    ended = {"stop_reason": "tool_use"}
    return [
        {"type": "message_start", "message": {**message, "content": nothing, "usage": begun}},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": ended, "usage": {"output_tokens": 10}},
        {"type": "message_stop"},
    ]


def _answering(
    model: str, catalog: ModelCatalog, frames: list[Mapping[str, object]], sent: list[str]
) -> BaseChatModel:
    llm = build_chat_model(
        model,
        catalog=catalog,
        keys=inert_keys(catalog),
        llm_override="",
        overrides=model_overrides(),
        streaming=True,
        meter=False,
    )
    body = "".join(
        (f"event: {frame['type']}\n" if "type" in frame else "") + f"data: {json.dumps(frame)}\n\n"
        for frame in frames
    )

    def send(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        stream = {"content-type": "text/event-stream"}
        return httpx.Response(200, request=request, headers=stream, text=body)

    assert isinstance(llm, ChatOpenAI | ChatAnthropic)
    sdk = (
        object_of(getattr, llm, "_async_client")
        if isinstance(llm, ChatAnthropic)
        else object_of(getattr, llm, "root_async_client")
    )
    assert isinstance(sdk, AsyncOpenAI | AsyncAnthropic)
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(send))
    return llm


async def _turn(llm: BaseChatModel, model: str, catalog: ModelCatalog) -> NodeCommand:
    return await llm_node(
        AgentState(messages=[HumanMessage(content="hi")], halted=False),
        llm_runtime(llm, model_catalog=catalog, pins={"llm_model": model}),
        {"configurable": {"thread_id": "1"}},
        rng=random.Random(0),  # noqa: S311
    )


_PROTOCOLS = pytest.mark.parametrize(
    ("model", "frames"),
    [
        ("qwen3.8-max", _chat),
        ("gpt-6.1-sol", _responses),
        ("claude-opus-5-6", _anthropic),
        ("deepseek-flash", _anthropic),
    ],
)


@_PROTOCOLS
@pytest.mark.parametrize("arguments", ['{"code":"pass"', '{"code":"pas'], ids=["brace", "string"])
async def test_cut_arguments_end_the_turn_and_are_booked_once(
    model: str,
    frames: Frames,
    arguments: str,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    sent: list[str] = []
    llm = _answering(model, model_catalog, frames(arguments), sent)
    with pytest.raises(LLMStreamCorruptedError, match="execute_code"):
        await _turn(llm, model, model_catalog)
    [row] = loguru_records.extras(event="llm_usage")
    assert (len(sent), row["in_total"], row["out_total"]) == (1, 100, 10)


@_PROTOCOLS
@pytest.mark.parametrize(
    "arguments", ['{"code":"a\\nb"}', '{"code":"a\nb"}'], ids=["escaped", "raw"]
)
async def test_whole_arguments_run(
    model: str,
    frames: Frames,
    arguments: str,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    result = await _turn(
        _answering(model, model_catalog, frames(arguments), []), model, model_catalog
    )
    reply = command_messages(result)[0]
    assert isinstance(reply, AIMessage)
    assert (result.goto, reply.tool_calls[0]["args"]) == (EXEC, {"code": "a\nb"})
    assert len(loguru_records.extras(event="llm_usage")) == 1
