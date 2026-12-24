"""A usage report that cannot be read costs the price, never the reply it arrives with.

The real provider clients run here, on answers of a scripted transport.
"""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx2 as httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import model_overrides
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from base.lm.usage.recording import CallRecorder
from base.log.tests.log_records import LogRecords
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.providers.google.tests.gemini_server import GeminiServer
from meiva_harness.lm.providers.google.tests.gemini_server import gemini_server as gemini_server
from meiva_harness.lm.tests.packages.model_catalog import inert_keys
from meiva_harness.lm.usage import log_usage_from_message
from meiva_harness.lm.usage_reading import usage_of

type Usage = Mapping[str, object] | str

_CHAT = ("kimi-k3", "qwen3.8-max", "mimo-v2.6-pro", "glm-5.3")
_RESPONSES = ("gpt-6.1-sol",)
_ANTHROPIC = ("claude-opus-5-6", "deepseek-flash")


def _sse(*events: Mapping[str, object] | str) -> str:
    lines: list[str] = []
    for event in events:
        if isinstance(event, str):
            lines.append(f"data: {event}\n\n")
        else:
            name = event.get("type")
            lines.append((f"event: {name}\n" if name else "") + f"data: {json.dumps(event)}\n\n")
    return "".join(lines)


def _chat(usage: Usage, stream: bool) -> object:
    head: dict[str, object] = {"id": "c1", "created": 1, "model": "m"}
    if not stream:
        message = {"role": "assistant", "content": "kept"}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        return {**head, "object": "chat.completion", "choices": [choice], "usage": usage}
    head["object"] = "chat.completion.chunk"
    text = {"index": 0, "delta": {"role": "assistant", "content": "kept"}, "finish_reason": None}
    stop: dict[str, object] = {"index": 0, "delta": {}, "finish_reason": "stop"}
    return _sse(
        {**head, "choices": [text]},
        {**head, "choices": [stop]},
        {**head, "choices": [], "usage": usage},
        "[DONE]",
    )


def _responses(usage: Usage, stream: bool) -> object:
    annotations: list[object] = []
    part = {"type": "output_text", "text": "kept", "annotations": annotations}
    item = {"type": "message", "id": "i1", "role": "assistant", "status": "completed"}
    response = {
        "id": "r1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "m",
        "output": [{**item, "content": [part]}],
        "usage": usage,
    }
    if not stream:
        return response
    delta = {"type": "response.output_text.delta", "item_id": "i1", "output_index": 0}
    return _sse(
        {**delta, "content_index": 0, "delta": "kept", "sequence_number": 1},
        {"type": "response.completed", "response": response, "sequence_number": 2},
    )


def _anthropic(usage: Usage, stream: bool) -> object:
    message: dict[str, object] = {"id": "m1", "type": "message", "role": "assistant", "model": "m"}
    text = {"type": "text", "text": "kept"}
    if not stream:
        return {**message, "content": [text], "stop_reason": "end_turn", "usage": usage}
    nothing: list[object] = []
    start = {**message, "content": nothing, "usage": {"input_tokens": 100, "output_tokens": 1}}
    return _sse(
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {**text, "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "kept"},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
        {"type": "message_stop"},
    )


def _served(body: object) -> Callable[[httpx.Request], httpx.Response]:
    def send(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            stream = {"content-type": "text/event-stream"}
            return httpx.Response(200, request=request, headers=stream, text=body)
        return httpx.Response(200, request=request, json=body)

    return send


def _build(model: str, catalog: ModelCatalog, *, stream: bool, url: str | None = None) -> Any:
    return build_chat_model(
        model,
        catalog=catalog,
        keys=inert_keys(catalog),
        llm_override="",
        overrides=model_overrides(),
        streaming=stream,
        meter=False,
        base_url=url,
    )


def _answering(model: str, catalog: ModelCatalog, body: object, *, stream: bool) -> BaseChatModel:
    llm = _build(model, catalog, stream=stream)
    sdk = llm._async_client if model in _ANTHROPIC else llm.root_async_client
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(_served(body)))
    return llm


async def _reply(llm: Runnable[Any, Any], *, stream: bool) -> AIMessage:
    if not stream:
        return await llm.ainvoke("hi")
    chunks = [chunk async for chunk in llm.astream("hi")]
    reply = chunks[0]
    for chunk in chunks[1:]:
        reply += chunk
    return reply


def _booked(reply: AIMessage, model: str, catalog: ModelCatalog) -> CallUsage:
    booked: list[CallUsage] = []
    recorder = CallRecorder(booked.append, seeded_rng())
    now = datetime(2026, 12, 24, tzinfo=UTC)
    log_usage_from_message(reply, model, catalog=catalog.recording(recorder), now=now)
    [call] = booked
    return call


_CASES: list[tuple[tuple[str, ...], Callable[[Usage, bool], object], Usage, list[Usage]]] = [
    (
        _CHAT,
        _chat,
        {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        [
            "unavailable",
            {"total_tokens": 130},
            {"prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": "none"},
            {"prompt_tokens": -100, "completion_tokens": 10},
            {"prompt_tokens": "100", "completion_tokens": 10},
            {"prompt_tokens": 100, "total_tokens": 110},
        ],
    ),
    (
        _RESPONSES,
        _responses,
        {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        [
            "unavailable",
            {"total_tokens": 130},
            {"input_tokens": 100, "output_tokens": 10, "input_tokens_details": "none"},
            {"input_tokens": -100, "output_tokens": 10},
            {"input_tokens": 100, "total_tokens": 110},
        ],
    ),
    (
        _ANTHROPIC,
        _anthropic,
        {"input_tokens": 100, "output_tokens": 10},
        [
            "unavailable",
            {"output_tokens": 10},
            {"input_tokens": 100, "output_tokens": 10, "cache_creation": "none"},
            {"input_tokens": -5, "output_tokens": 10, "cache_read_input_tokens": 100},
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_creation_input_tokens": 50,
                "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 0},
            },
        ],
    ),
]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("model", "answer", "readable", "usage"),
    [
        (model, answer, good, bad)
        for models, answer, good, bads in _CASES
        for model in models
        for bad in bads
    ],
)
async def test_the_reply_outlives_a_usage_report_that_cannot_be_read(
    model: str,
    answer: Callable[[Usage, bool], object],
    readable: Usage,
    usage: Usage,
    stream: bool,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    fine = _answering(model, model_catalog, answer(readable, stream), stream=stream)
    counted = usage_of(await _reply(fine, stream=stream))
    assert isinstance(counted, UsageReading)
    assert (counted.tokens_in, counted.tokens_out) == (100, 10)
    assert not loguru_records.extras(event="llm_usage_unreadable")

    broken = _answering(model, model_catalog, answer(usage, stream), stream=stream)
    reply = await _reply(broken, stream=stream)

    assert reply.text == "kept"
    reading = usage_of(reply)
    assert isinstance(reading, Unpriced)
    assert reading.cause == "bad_usage"
    assert _booked(reply, model, model_catalog).cost_usd is None
    [warning] = loguru_records.extras(event="llm_usage_unreadable", level="WARNING")
    assert warning["usage"] == usage


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "usage",
    [
        "unavailable",
        {"totalTokenCount": 130},
        {"promptTokenCount": "many", "candidatesTokenCount": 10},
        {"promptTokenCount": 100, "candidatesTokenCount": 10, "promptTokensDetails": "none"},
        {"promptTokenCount": -100, "candidatesTokenCount": 10},
        {"promptTokenCount": 100, "totalTokenCount": 110},
    ],
)
async def test_a_gemini_reply_outlives_a_usage_report_that_cannot_be_read(
    usage: Usage,
    stream: bool,
    model_catalog: ModelCatalog,
    gemini_server: GeminiServer,
    loguru_records: LogRecords,
) -> None:
    model = "gemini-3.8-flash"
    llm = _build(model, model_catalog, stream=stream, url=gemini_server.url)
    candidate = {"content": {"role": "model", "parts": [{"text": "kept"}]}, "finishReason": "STOP"}
    good = {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110}

    gemini_server.reply = {"candidates": [candidate], "usageMetadata": good}
    counted = usage_of(await _reply(llm, stream=stream))
    assert counted == UsageReading(100, 10, cache_read=0)

    gemini_server.reply = {"candidates": [candidate], "usageMetadata": usage}
    reply = await _reply(llm, stream=stream)

    assert reply.text == "kept"
    reading = usage_of(reply)
    assert isinstance(reading, Unpriced)
    assert reading.cause == "bad_usage"
    assert _booked(reply, model, model_catalog).cost_usd is None
    [warning] = loguru_records.extras(event="llm_usage_unreadable", level="WARNING")
    assert warning["usage"] == usage


@pytest.mark.parametrize("total", [500, -1, "many"])
@pytest.mark.parametrize("stream", [True, False])
async def test_a_total_takes_no_part_in_the_reading(
    stream: bool, total: object, model_catalog: ModelCatalog, gemini_server: GeminiServer
) -> None:
    for models, answer, readable, _ in _CASES:
        assert isinstance(readable, Mapping)
        body = answer({**readable, "total_tokens": total}, stream)
        reply = await _reply(
            _answering(models[0], model_catalog, body, stream=stream), stream=stream
        )
        reading = usage_of(reply)
        assert isinstance(reading, UsageReading)
        assert (reply.text, reading.tokens_in, reading.tokens_out) == ("kept", 100, 10)

    candidate = {"content": {"role": "model", "parts": [{"text": "kept"}]}, "finishReason": "STOP"}
    counts = {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": total}
    gemini_server.reply = {"candidates": [candidate], "usageMetadata": counts}
    llm = _build("gemini-3.8-flash", model_catalog, stream=stream, url=gemini_server.url)
    assert usage_of(await _reply(llm, stream=stream)) == UsageReading(100, 10, cache_read=0)
