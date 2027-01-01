"""Usage is taken out of the wire frames and read once; a bad report costs the price, never the reply.

The real provider clients run here, on answers of a scripted transport.
"""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol, cast

import httpx2 as httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.messages.ai import add_ai_message_chunks

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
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
from meiva_harness.lm.usage import log_usage_from_message, usage_model
from meiva_harness.lm.usage_reading import usage_of

type Usage = Mapping[str, object] | str


class Answer(Protocol):
    def __call__(self, usage: Usage, stream: bool, **billing: object) -> object: ...


_CHAT = ("kimi-k3", "qwen3.8-max", "mimo-v2.6-pro", "glm-5.3")
_RESPONSES = ("gpt-6.1-sol", "grok-4.7")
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


def _chat(usage: Usage, stream: bool, **billing: object) -> object:
    head: dict[str, object] = {**billing, "id": "c1", "created": 1, "model": "m"}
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


def _responses(usage: Usage, stream: bool, **billing: object) -> object:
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
        **billing,
    }
    if not stream:
        return response
    delta = {"type": "response.output_text.delta", "item_id": "i1", "output_index": 0}
    return _sse(
        {**delta, "content_index": 0, "delta": "kept", "sequence_number": 1},
        {"type": "response.completed", "response": response, "sequence_number": 2},
    )


def _anthropic(usage: Usage, stream: bool, **_billing: object) -> object:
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


def _build(
    model: str, catalog: ModelCatalog, *, stream: bool, url: str | None = None
) -> BaseChatModel:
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


class _HasClient(Protocol):
    _client: httpx.Client | httpx.AsyncClient


def _set_sdk_client(sdk: object, client: httpx.Client | httpx.AsyncClient) -> None:
    cast("_HasClient", sdk)._client = client


def _answering(
    model: str, catalog: ModelCatalog, body: object, *, stream: bool, anthropic: bool = False
) -> BaseChatModel:
    llm = _build(model, catalog, stream=stream)
    sdk = (
        object_of(getattr, llm, "_async_client")
        if anthropic or model in _ANTHROPIC
        else object_of(getattr, llm, "root_async_client")
    )
    _set_sdk_client(sdk, httpx.AsyncClient(transport=httpx.MockTransport(_served(body))))
    return llm


async def _reply(llm: BaseChatModel, *, stream: bool) -> AIMessage:
    if not stream:
        return await llm.ainvoke("hi")
    chunks: list[AIMessageChunk] = []
    async for chunk in llm.astream("hi"):
        assert isinstance(chunk, AIMessageChunk)
        chunks.append(chunk)
    return _merged(chunks)


def _merged(chunks: list[AIMessageChunk]) -> AIMessageChunk:
    return add_ai_message_chunks(chunks[0], *chunks[1:])


def _booked(reply: AIMessage, model: str, catalog: ModelCatalog) -> CallUsage:
    booked: list[CallUsage] = []
    recorder = CallRecorder(booked.append, seeded_rng())
    now = datetime(2026, 12, 24, tzinfo=UTC)
    log_usage_from_message(reply, model, catalog=catalog.recording(recorder), now=now)
    [call] = booked
    return call


_COUNTED = {"prompt_tokens": 100, "completion_tokens": 10}
_READ = {"input_tokens": 100, "output_tokens": 10}

_UNREADABLE: list[tuple[tuple[str, ...], Answer, list[Usage]]] = [
    (
        _CHAT,
        _chat,
        [
            "unavailable",
            {"total_tokens": 130},
            {**_COUNTED, "prompt_tokens_details": "none"},
            {**_COUNTED, "prompt_tokens_details": {"cached_tokens": 101}},
            {**_COUNTED, "prompt_tokens": -100},
            {**_COUNTED, "prompt_tokens": "100"},
            {"prompt_tokens": 100, "total_tokens": 110},
        ],
    ),
    (
        _RESPONSES,
        _responses,
        [
            "unavailable",
            {"total_tokens": 130},
            {**_READ, "input_tokens_details": "none"},
            {**_READ, "input_tokens": -100},
            {"input_tokens": 100, "total_tokens": 110},
        ],
    ),
    (
        _ANTHROPIC,
        _anthropic,
        [
            "unavailable",
            {"input_tokens": 100},
            {**_READ, "cache_creation": "none"},
            {**_READ, "input_tokens": -5, "cache_read_input_tokens": 100},
            {
                **_READ,
                "cache_creation_input_tokens": 50,
                "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 0},
            },
        ],
    ),
]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("model", "answer", "usage"),
    [
        (model, answer, bad)
        for models, answer, bads in _UNREADABLE
        for model in models
        for bad in bads
    ],
)
async def test_the_reply_outlives_a_usage_report_that_cannot_be_read(
    model: str,
    answer: Answer,
    usage: Usage,
    stream: bool,
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    llm = _answering(model, model_catalog, answer(usage, stream), stream=stream)
    reply = await _reply(llm, stream=stream)

    assert reply.text == "kept"
    _assert_unreadable(reply, model, usage, model_catalog, loguru_records)


def _assert_unreadable(
    reply: AIMessage, model: str, usage: Usage, catalog: ModelCatalog, records: LogRecords
) -> None:
    reading = usage_of(reply)
    assert isinstance(reading, Unpriced)
    assert reading.cause == "bad_usage"
    booked = _booked(reply, model, catalog)
    assert (booked.tokens_in, booked.tokens_out, booked.cost_usd) == (0, 0, None)
    [warning] = records.extras(event="llm_usage_unpriced", level="WARNING")
    reported = usage if isinstance(usage, str) else next(iter(usage))
    assert reported in str(warning["detail"])


# What a provider may leave out, and how the parts of its report join.
_READABLE: list[tuple[str, Answer, Usage, UsageReading]] = [
    *((model, _chat, {**_COUNTED, "total_tokens": 110}, UsageReading(100, 10)) for model in _CHAT),
    ("kimi-k3", _chat, {**_COUNTED, "cached_tokens": 60}, UsageReading(100, 10, cache_read=60)),
    (
        "qwen3.8-max",
        _chat,
        {
            **_COUNTED,
            "prompt_tokens_details": {"cached_tokens": 60, "audio_tokens": None},
            "completion_tokens_details": {"reasoning_tokens": 4},
        },
        UsageReading(100, 10, 4, cache_read=60),
    ),
    (
        "glm-5.3",
        _chat,
        {**_COUNTED, "prompt_tokens_details": None, "completion_tokens_details": None},
        UsageReading(100, 10),
    ),
    ("gpt-6.1-sol", _responses, _READ, UsageReading(100, 10)),
    (
        "gpt-6.1-sol",
        _responses,
        {
            **_READ,
            "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 70},
            "output_tokens_details": {"reasoning_tokens": 4},
        },
        UsageReading(100, 10, 4, cache_read=20, cache_write=70),
    ),
    (
        "grok-4.7",
        _responses,
        {
            **_READ,
            "input_tokens_details": {"cached_tokens": 20},
            "output_tokens_details": {"reasoning_tokens": 4},
        },
        UsageReading(100, 10, 4, cache_read=20),
    ),
    *((model, _anthropic, _READ, UsageReading(100, 10)) for model in _ANTHROPIC),
    (
        "claude-opus-5-6",
        _anthropic,
        {
            **_READ,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 700,
            "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 400},
            "output_tokens_details": {"thinking_tokens": 4},
        },
        UsageReading(1_000, 10, 4, cache_read=200, cache_write_5m=300, cache_write_1h=400),
    ),
    (
        "claude-opus-5-6",
        _anthropic,
        {
            **_READ,
            "cache_creation_input_tokens": 30,
            "cache_creation": {"ephemeral_5m_input_tokens": None, "ephemeral_1h_input_tokens": 30},
        },
        UsageReading(130, 10, cache_write_1h=30),
    ),
]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("total", [None, 500, -1, "many"])
@pytest.mark.parametrize(("model", "answer", "usage", "expected"), _READABLE)
async def test_a_report_is_read_as_its_protocol_means_it_and_its_total_is_not(
    model: str,
    answer: Answer,
    usage: Mapping[str, object],
    expected: UsageReading,
    total: object,
    stream: bool,
    model_catalog: ModelCatalog,
) -> None:
    body = answer({**usage, "total_tokens": total}, stream)
    reply = await _reply(_answering(model, model_catalog, body, stream=stream), stream=stream)
    assert (reply.text, usage_of(reply)) == ("kept", expected)


async def test_a_streamed_anthropic_reply_ends_with_the_counts_that_changed(
    model_catalog: ModelCatalog,
) -> None:
    body = _anthropic({"output_tokens": 10, "input_tokens": None}, stream=True)
    reply = await _reply(
        _answering("claude-opus-5-6", model_catalog, body, stream=True), stream=True
    )
    assert usage_of(reply) == UsageReading(100, 10)


async def test_moonshot_reports_usage_on_the_choice(model_catalog: ModelCatalog) -> None:
    choice = {"index": 0, "delta": {"content": "kept"}, "finish_reason": "stop", "usage": _COUNTED}
    chunk = {"id": "c1", "created": 1, "model": "m", "object": "chat.completion.chunk"}
    body = _sse({**chunk, "choices": [choice]}, "[DONE]")
    reply = await _reply(_answering("kimi-k3", model_catalog, body, stream=True), stream=True)
    assert (reply.text, usage_of(reply)) == ("kept", UsageReading(100, 10))


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("tier", [[], {}, 7])
@pytest.mark.parametrize(
    ("model", "answer", "usage"),
    [(model, _chat, _COUNTED) for model in _CHAT] + [("gpt-6.1-sol", _responses, _READ)],
)
async def test_the_reply_outlives_a_malformed_service_receipt(
    model: str,
    answer: Answer,
    usage: Usage,
    tier: object,
    stream: bool,
    model_catalog: ModelCatalog,
) -> None:
    body = answer(usage, stream, service_tier=tier)
    reply = await _reply(_answering(model, model_catalog, body, stream=stream), stream=stream)
    assert (reply.text, usage_of(reply)) == ("kept", UsageReading(100, 10))
    assert _booked(reply, model, model_catalog).cost_usd is not None


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("model", "answer", "receipt", "served"),
    [
        ("gpt-6.1-sol", _responses, "priority", "gpt-6.1-sol-fast"),
        ("gpt-6.1-sol", _responses, "default", "gpt-6.1-sol"),
        ("gpt-6.1-sol", _responses, [], None),
        ("claude-opus-5-5", _anthropic, "fast", "claude-opus-5-5-fast"),
        ("claude-opus-5-5", _anthropic, "standard", "claude-opus-5-5"),
        ("claude-opus-5-5", _anthropic, [], None),
    ],
)
async def test_a_fast_call_is_billed_by_its_receipt(
    model: str,
    answer: Answer,
    receipt: object,
    served: str | None,
    stream: bool,
    model_catalog: ModelCatalog,
) -> None:
    anthropic = answer is _anthropic
    body = (
        answer({**_READ, "speed": receipt}, stream)
        if anthropic
        else answer(_READ, stream, service_tier=receipt)
    )
    llm = _answering(f"{model}-fast", model_catalog, body, stream=stream, anthropic=anthropic)
    billed = usage_model(await _reply(llm, stream=stream), f"{model}-fast", catalog=model_catalog)
    assert billed == served or (served is None and isinstance(billed, Unpriced))


@pytest.mark.parametrize(
    ("final", "served"),
    [
        ({"service_tier": "priority"}, "gpt-6.1-sol-fast"),
        ({"service_tier": "default"}, "gpt-6.1-sol"),
        ({"service_tier": []}, None),
        ({"service_tier": None}, None),
        ({}, None),
    ],
)
async def test_a_responses_receipt_counts_only_beside_the_final_usage(
    final: dict[str, object], served: str | None, model_catalog: ModelCatalog
) -> None:
    begun: dict[str, object] = {"id": "r1", "object": "response", "created_at": 1, "model": "m"}
    opened = {**begun, "status": "in_progress", "output": list[object](), "usage": None}
    created = {"type": "response.created", "sequence_number": 0}
    body = _sse({**created, "response": {**opened, "service_tier": "priority"}}) + str(
        _responses(_READ, True, **final)
    )
    model = "gpt-6.1-sol-fast"
    reply = await _reply(_answering(model, model_catalog, body, stream=True), stream=True)
    billed = usage_model(reply, model, catalog=model_catalog)
    assert (reply.text, usage_of(reply)) == ("kept", UsageReading(100, 10))
    assert billed == served or (served is None and isinstance(billed, Unpriced))


@pytest.mark.parametrize(
    ("final", "served"),
    [
        ({}, "claude-opus-5-5-fast"),
        ({"speed": None}, "claude-opus-5-5-fast"),
        ({"speed": "standard"}, "claude-opus-5-5"),
        ({"speed": []}, None),
    ],
)
async def test_an_anthropic_speed_is_joined_like_the_counts(
    final: dict[str, object], served: str | None, model_catalog: ModelCatalog
) -> None:
    body = str(_anthropic({"output_tokens": 10, **final}, True)).replace(
        '"output_tokens": 1}', '"output_tokens": 1, "speed": "fast"}'
    )
    model = "claude-opus-5-5-fast"
    llm = _answering(model, model_catalog, body, stream=True, anthropic=True)
    billed = usage_model(await _reply(llm, stream=True), model, catalog=model_catalog)
    assert billed == served or (served is None and isinstance(billed, Unpriced))


@pytest.mark.parametrize("on_choice", [False, True])
async def test_a_report_in_the_frame_of_the_last_text_is_final(
    on_choice: bool, model_catalog: ModelCatalog
) -> None:
    choice = {"index": 0, "delta": {"content": "kept"}, "finish_reason": "stop"}
    usage = {"usage": _COUNTED}
    chunk = {"id": "c1", "created": 1, "model": "m", "object": "chat.completion.chunk"}
    frame = (
        {**chunk, "choices": [{**choice, **usage}]}
        if on_choice
        else {**chunk, "choices": [choice], **usage}
    )
    model = "qwen3.8-max"
    llm = _answering(model, model_catalog, _sse(frame, "[DONE]"), stream=True)
    reply = await _reply(llm, stream=True)
    assert (reply.text, usage_of(reply)) == ("kept", UsageReading(100, 10))


@pytest.mark.parametrize("terminal", ["completed", "incomplete"])
@pytest.mark.parametrize("final", [None, _READ], ids=["no final usage", "final usage"])
async def test_only_a_terminal_responses_event_reports_usage(
    final: Usage | None, terminal: str, model_catalog: ModelCatalog
) -> None:
    begun = {"id": "r1", "object": "response", "created_at": 1, "model": "m"}
    early = {
        **begun,
        "status": "in_progress",
        "output": list[object](),
        "usage": {"input_tokens": 7, "output_tokens": 1},
        "service_tier": "priority",
    }
    call = {"type": "function_call", "id": "f1", "call_id": "k1", "name": "t", "arguments": "{}"}
    added = {"type": "response.output_item.added", "output_index": 0, "sequence_number": 1}
    ended = {**early, "status": terminal, "output": [call], "usage": final}
    body = _sse(
        {"type": "response.in_progress", "response": early, "sequence_number": 0},
        {**added, "item": call},
        {"type": f"response.{terminal}", "response": ended, "sequence_number": 2},
    )
    llm = _answering("gpt-6.1-sol", model_catalog, body, stream=True)
    reading = usage_of(await _reply(llm, stream=True))
    assert reading == UsageReading(100, 10) if final else isinstance(reading, Unpriced)


def _then(body: object, *events: Mapping[str, object]) -> str:
    """`body` with `events` after everything it says about usage."""
    text = str(body)
    end = text.rfind("event: message_stop")
    end = text.rfind("data: [DONE]") if end < 0 else end
    end = len(text) if end < 0 else end
    return text[:end] + _sse(*events) + text[end:]


_MORE_CHAT = {"id": "c1", "created": 1, "model": "m", "object": "chat.completion.chunk"}
_MORE_RESPONSES = {
    "type": "response.output_text.delta",
    "item_id": "i1",
    "output_index": 0,
    "content_index": 0,
    "sequence_number": 3,
}


@pytest.mark.parametrize(
    ("model", "body", "event", "more"),
    [
        (
            "qwen3.8-max",
            _chat(_COUNTED, True),
            {**_MORE_CHAT, "choices": [{"index": 0, "delta": {"content": " on"}}]},
            True,
        ),
        (
            "qwen3.8-max",
            _chat(_COUNTED, True),
            {
                **_MORE_CHAT,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}],
            },
            False,
        ),
        ("gpt-6.1-sol", _responses(_READ, True), {**_MORE_RESPONSES, "delta": " on"}, True),
        (
            "claude-opus-5-6",
            _anthropic(_READ, True),
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": " on"},
            },
            True,
        ),
    ],
    ids=["chat", "chat without content", "responses", "anthropic"],
)
async def test_a_report_the_reply_went_on_after_is_not_final(
    model: str,
    body: object,
    event: Mapping[str, object],
    more: bool,
    model_catalog: ModelCatalog,
) -> None:
    llm = _answering(model, model_catalog, _then(body, event), stream=True)
    reading = usage_of(await _reply(llm, stream=True))
    assert reading == UsageReading(100, 10) if not more else isinstance(reading, Unpriced)


@pytest.mark.parametrize("model", [*_CHAT, *_RESPONSES, *_ANTHROPIC])
@pytest.mark.parametrize("stream", [True, False])
def test_a_synchronous_call_is_read_too(
    model: str, stream: bool, model_catalog: ModelCatalog
) -> None:
    answer, usage = (
        (_chat, _COUNTED)
        if model in _CHAT
        else (_responses if model in _RESPONSES else _anthropic, _READ)
    )
    llm = _build(model, model_catalog, stream=stream)
    sdk = (
        object_of(getattr, llm, "_client")
        if model in _ANTHROPIC
        else object_of(getattr, llm, "root_client")
    )
    _set_sdk_client(
        sdk, httpx.Client(transport=httpx.MockTransport(_served(answer(usage, stream))))
    )
    if stream:
        chunks = list(llm.stream("hi"))
        assert all(isinstance(chunk, AIMessageChunk) for chunk in chunks)
        merged = _merged([chunk for chunk in chunks if isinstance(chunk, AIMessageChunk)])
        assert usage_of(merged) == UsageReading(100, 10)
    else:
        assert usage_of(llm.invoke("hi")) == UsageReading(100, 10)


async def test_calls_running_side_by_side_keep_their_own_usage(model_catalog: ModelCatalog) -> None:
    def send(request: httpx.Request) -> httpx.Response:
        asked = object_of(json.loads, request.content)
        assert is_object_dict(asked)
        messages = asked["messages"]
        assert is_object_list(messages) and is_object_dict(messages[0])
        content = messages[0]["content"]
        assert isinstance(content, str)
        body = _chat({"prompt_tokens": int(content), "completion_tokens": 1}, True)
        stream = {"content-type": "text/event-stream"}
        return httpx.Response(200, request=request, headers=stream, text=str(body))

    llm = _build("glm-5.3", model_catalog, stream=True)
    _set_sdk_client(
        object_of(getattr, llm, "root_async_client"),
        httpx.AsyncClient(transport=httpx.MockTransport(send)),
    )
    streams = [llm.astream(str(size)) for size in (100, 200)]
    replies: list[list[AIMessageChunk]] = []
    for stream in streams:
        first = await anext(stream)
        assert isinstance(first, AIMessageChunk)
        replies.append([first])
    for reply, stream in zip(replies, streams, strict=True):
        async for chunk in stream:
            assert isinstance(chunk, AIMessageChunk)
            reply.append(chunk)
    merged = [_merged(chunks) for chunks in replies]
    assert [usage_of(reply) for reply in merged] == [UsageReading(100, 1), UsageReading(200, 1)]


# --- Gemini, over HTTP -----------------------------------------------------------------------

_GEMINI = "gemini-3.8-flash"
_GEMINI_COUNTED = {"promptTokenCount": 100, "candidatesTokenCount": 10}


def _gemini_chunk(usage: object, *, last: bool = True) -> dict[str, object]:
    candidate: dict[str, object] = {"content": {"role": "model", "parts": [{"text": "kept"}]}}
    if last:
        candidate["finishReason"] = "STOP"
    return {"candidates": [candidate], "usageMetadata": usage}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "usage",
    [
        "unavailable",
        {"totalTokenCount": 130},
        {"promptTokenCount": 100},
        {"promptTokenCount": 100, "totalTokenCount": 110},
        {**_GEMINI_COUNTED, "promptTokenCount": "many"},
        {**_GEMINI_COUNTED, "promptTokenCount": -100},
        {**_GEMINI_COUNTED, "cachedContentTokenCount": 101},
    ],
)
async def test_a_gemini_reply_outlives_a_usage_report_that_cannot_be_read(
    usage: Usage,
    stream: bool,
    model_catalog: ModelCatalog,
    gemini_server: GeminiServer,
    loguru_records: LogRecords,
) -> None:
    gemini_server.reply = _gemini_chunk(usage)
    llm = _build(_GEMINI, model_catalog, stream=stream, url=gemini_server.url)
    reply = await _reply(llm, stream=stream)
    assert reply.text == "kept"
    _assert_unreadable(reply, _GEMINI, usage, model_catalog, loguru_records)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (_GEMINI_COUNTED, UsageReading(100, 10, cache_read=0)),
        ({**_GEMINI_COUNTED, "totalTokenCount": "many"}, UsageReading(100, 10, cache_read=0)),
        ({**_GEMINI_COUNTED, "promptTokensDetails": "x"}, UsageReading(100, 10, cache_read=0)),
        ({"promptTokenCount": 100, "thoughtsTokenCount": 4}, UsageReading(100, 4, 4, cache_read=0)),
        (
            {
                **_GEMINI_COUNTED,
                "thoughtsTokenCount": 4,
                "toolUsePromptTokenCount": 20,
                "cachedContentTokenCount": 60,
            },
            UsageReading(120, 14, 4, cache_read=60),
        ),
    ],
)
async def test_a_gemini_report_is_read_as_google_means_it(
    usage: Usage,
    expected: UsageReading,
    stream: bool,
    model_catalog: ModelCatalog,
    gemini_server: GeminiServer,
) -> None:
    gemini_server.reply = _gemini_chunk(usage)
    llm = _build(_GEMINI, model_catalog, stream=stream, url=gemini_server.url)
    reply = await _reply(llm, stream=stream)
    assert (reply.text, usage_of(reply)) == ("kept", expected)
    if stream:
        sent = list(llm.stream("hi"))
        assert all(isinstance(chunk, AIMessageChunk) for chunk in sent)
        assert (
            usage_of(_merged([chunk for chunk in sent if isinstance(chunk, AIMessageChunk)]))
            == expected
        )
    else:
        assert usage_of(llm.invoke("hi")) == expected


@pytest.mark.parametrize(
    ("reports", "expected"),
    [
        ([{"promptTokenCount": 100}, _GEMINI_COUNTED], UsageReading(100, 10, cache_read=0)),
        ([_GEMINI_COUNTED, "bad", _GEMINI_COUNTED], UsageReading(100, 10, cache_read=0)),
        ([None, _GEMINI_COUNTED], UsageReading(100, 10, cache_read=0)),
        ([_GEMINI_COUNTED, None], None),
        ([_GEMINI_COUNTED, "bad"], None),
    ],
)
async def test_the_last_report_of_a_gemini_stream_counts_when_no_text_follows_it(
    reports: list[object],
    expected: UsageReading | None,
    model_catalog: ModelCatalog,
    gemini_server: GeminiServer,
) -> None:
    last = len(reports) - 1
    gemini_server.chunks = [
        _gemini_chunk(usage, last=index == last) for index, usage in enumerate(reports)
    ]
    llm = _build(_GEMINI, model_catalog, stream=True, url=gemini_server.url)
    reply = await _reply(llm, stream=True)
    reading = usage_of(reply)
    assert reply.text == "kept" * len(reports)
    assert reading == expected or (expected is None and isinstance(reading, Unpriced))
