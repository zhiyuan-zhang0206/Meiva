"""The preserved-thinking prefix 400 and its recovery, over the real SDK against a local server."""

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.exceptions import ModelInvalidRequestError
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from base.host.boundary.json_values import is_object_dict
from base.log import logger
from meiva_harness.lm.compat.anthropic_thinking import ThinkingTokensChatAnthropic
from meiva_harness.lm.provider_api import BuildContext, ProviderKeys, ThinkingConfig
from meiva_harness.lm.providers.anthropic.provider import PROVIDER, build

_MISMATCH = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a "
    "different conversation. Remove the block, or set "
    '`thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
)
_DROPPED = {
    "type": "thinking_dropped",
    "path": "messages.1.content.0",
    "reason": "prefix_binding_mismatch",
}
_CALLS = ["invoke", "stream", "ainvoke", "astream"]


@dataclass
class _Received:
    beta: str
    body: dict[str, object]

    @property
    def drops_blocks(self) -> bool:
        thinking = self.body.get("thinking")
        return is_object_dict(thinking) and thinking.get("block_binding") == {
            "prefix_mismatch_behavior": "drop_block"
        }


@dataclass
class _Api:
    """A history whose prefix changed: refused unless the request asks to drop blocks."""

    url: str = ""
    refusal: str = _MISMATCH
    drop_block_helps: bool = True
    received: list[_Received] = field(default_factory=list)


def _message(model: object, dropped: bool) -> dict[str, object]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "input_transformations": [_DROPPED] if dropped else [],
    }


def _events(message: dict[str, object]) -> str:
    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


@pytest.fixture
def api() -> Iterator[_Api]:
    state = _Api()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request = _Received(self.headers.get("anthropic-beta", ""), body)
            state.received.append(request)
            if not (request.drops_blocks and state.drop_block_helps):
                error = {"type": "invalid_request_error", "message": state.refusal}
                status, kind = 400, "application/json"
                payload = json.dumps({"type": "error", "error": error})
            elif body.get("stream"):
                status, kind = 200, "text/event-stream"
                payload = _events(_message(body["model"], dropped=True))
            else:
                status, kind = 200, "application/json"
                payload = json.dumps(_message(body["model"], dropped=True))
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload.encode())))
            self.end_headers()
            _ = self.wfile.write(payload.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        yield messages
    finally:
        logger.remove(sink)


def _llm(
    api: _Api, model: str = "claude-opus-5-6", thinking: ThinkingConfig | None = None
) -> ThinkingTokensChatAnthropic:
    llm = build(
        BuildContext(
            model=model,
            spec=PROVIDER.models[model],
            thinking=thinking,
            resolved_effort="high",
            disable_streaming=False,
            timeout=10,
            thinking_budget_tokens=0,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "test-not-a-real-key"}),
        )
    )
    assert isinstance(llm, ThinkingTokensChatAnthropic)
    return llm.model_copy(update={"anthropic_api_url": api.url, "max_retries": 0})


async def _call(
    llm: ThinkingTokensChatAnthropic, how: str, history: list[BaseMessage]
) -> AIMessage:
    if how == "invoke":
        return llm.invoke(history)
    if how == "ainvoke":
        return await llm.ainvoke(history)
    chunks = (
        list(llm.stream(history)) if how == "stream" else [c async for c in llm.astream(history)]
    )
    reply = chunks[0]
    for chunk in chunks[1:]:
        reply += chunk
    return reply


@pytest.mark.parametrize("how", _CALLS)
async def test_a_changed_prefix_is_resent_once_with_drop_block(
    api: _Api, warnings: list[str], how: str
) -> None:
    reply = await _call(_llm(api), how, [HumanMessage(content="go on")])

    assert reply.text == "ok"
    strict, recovery = api.received
    assert not strict.drops_blocks
    assert "thinking-binding-controls" not in strict.beta
    assert recovery.drops_blocks
    assert "thinking-binding-controls-2026-08-01" in recovery.beta
    assert recovery.body["messages"] == strict.body["messages"]
    assert len(warnings) == 1
    assert "bound to a different conversation" in warnings[0]


@pytest.mark.parametrize("how", _CALLS)
async def test_a_recovered_history_keeps_dropping_until_it_is_replaced(api: _Api, how: str) -> None:
    llm = _llm(api)
    first: list[BaseMessage] = [HumanMessage(content="go on")]
    reply = await _call(llm, how, first)

    api.received.clear()
    _ = await _call(llm, how, [*first, reply, HumanMessage(content="and then")])
    assert [request.drops_blocks for request in api.received] == [True]

    # Compaction replaces the history, and the marked reply goes with it.
    api.received.clear()
    _ = await _call(llm, how, [HumanMessage(content="summary")])
    assert [request.drops_blocks for request in api.received] == [False, True]


async def test_another_model_starts_strict_over_a_marked_history(api: _Api) -> None:
    first: list[BaseMessage] = [HumanMessage(content="go on")]
    reply = await _call(_llm(api), "astream", first)

    api.received.clear()
    history = [*first, reply, HumanMessage(content="and then")]
    _ = await _call(_llm(api, "claude-sonnet-5-6"), "astream", history)

    assert [request.drops_blocks for request in api.received] == [False, True]


@pytest.mark.parametrize("how", _CALLS)
@pytest.mark.parametrize(
    "refusal",
    [
        "model: claude-nope",
        "messages.1.content.0: Invalid `signature` in `thinking` block",
    ],
)
async def test_any_other_400_stays_a_permanent_failure(
    api: _Api, warnings: list[str], refusal: str, how: str
) -> None:
    api.refusal = refusal

    with pytest.raises(ModelInvalidRequestError):
        _ = await _call(_llm(api), how, [HumanMessage(content="go on")])

    assert len(api.received) == 1
    assert warnings == []


async def test_a_refused_recovery_is_not_retried_again(api: _Api) -> None:
    api.drop_block_helps = False

    with pytest.raises(ModelInvalidRequestError, match="bound to a different conversation"):
        _ = await _call(_llm(api), "astream", [HumanMessage(content="go on")])

    assert len(api.received) == 2


async def test_a_request_with_thinking_off_is_not_resent(api: _Api) -> None:
    llm = _llm(api, "claude-sonnet-5", thinking={"type": "disabled"})

    with pytest.raises(ModelInvalidRequestError, match="bound to a different conversation"):
        _ = await _call(llm, "astream", [HumanMessage(content="go on")])

    assert len(api.received) == 1
