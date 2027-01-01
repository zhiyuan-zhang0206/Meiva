"""Exercise the Grok builder through the chat factory and the Responses SDK."""

from __future__ import annotations

import os
from pathlib import Path

import httpx2 as httpx
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from openai import AsyncOpenAI
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.host.env.credentials import read_credentials_file
from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import MissingProviderKeyError, ProviderKeys
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.compat.provider_sdks.openai_chat import OpenAIChat
from meiva_harness.lm.factory import build_chat_model_bound
from meiva_harness.lm.provider_api import ThinkingConfig
from meiva_harness.lm.usage_reading import usage_of

_KEY = "test-grok-key"
_KEYS = ProviderKeys({"XAI_API_KEY": _KEY})
_OBJECT = TypeAdapter(dict[str, object])
_TOOL: dict[str, object] = {
    "name": "lookup",
    "description": "Look up a value.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}
_REASONING: dict[str, object] = {
    "type": "reasoning",
    "id": "rs_probe",
    "summary": [],
    "encrypted_content": "opaque",
}
_CALL = {
    "type": "function_call",
    "id": "fc_probe",
    "call_id": "call_probe",
    "name": "lookup",
    "arguments": "{}",
    "status": "completed",
}


def _grok(
    catalog: ModelCatalog,
    model: str,
    *,
    keys: ProviderKeys = _KEYS,
    effort: str | None = None,
    thinking: ThinkingConfig | None = None,
    prompt_cache_key: str | None = None,
) -> OpenAIChat:
    chat, _ = build_chat_model_bound(
        model,
        catalog=catalog,
        keys=keys,
        overrides=model_overrides(),
        llm_override="",
        reasoning_effort=effort,
        thinking=thinking,
        prompt_cache_key=prompt_cache_key,
        meter=False,
    )
    assert isinstance(chat, OpenAIChat)
    return chat


def test_grok_requires_the_host_credential(model_catalog: ModelCatalog, tmp_path: Path) -> None:
    with pytest.raises(MissingProviderKeyError, match="XAI_API_KEY"):
        _ = _grok(
            model_catalog, "grok-4.7", keys=ProviderKeys({"OPENAI_API_KEY": "test-openai-key"})
        )

    credentials = tmp_path / "credentials"
    _ = credentials.write_text(f"XAI_API_KEY={_KEY}\n")
    credentials.chmod(0o600)
    loaded = read_credentials_file(credentials, uid=os.getuid())
    chat = _grok(model_catalog, "grok-4.7", keys=ProviderKeys(loaded.delivered()))
    assert chat.model_name == "grok-4.7"


@pytest.mark.parametrize(
    ("model", "default", "explicit", "unsupported"),
    [("grok-4.7", "high", "xhigh", "none"), ("grok-5-beta", "medium", "max", "xhigh")],
)
def test_grok_effort_matches_the_selected_model(
    model_catalog: ModelCatalog, model: str, default: str, explicit: str, unsupported: str
) -> None:
    assert _grok(model_catalog, model).reasoning == {"effort": default, "summary": "auto"}
    assert _grok(model_catalog, model, effort=explicit).reasoning == {
        "effort": explicit,
        "summary": "auto",
    }
    assert _grok(model_catalog, model, thinking={"type": "disabled"}).reasoning == {"effort": "low"}
    with pytest.raises(ValueError, match=f"unsupported reasoning effort.*{model}"):
        _ = _grok(model_catalog, model, effort=unsupported)


async def test_grok_replays_reasoning_and_tool_result_on_responses(
    model_catalog: ModelCatalog,
) -> None:
    chat = _grok(model_catalog, "grok-4.7", effort="low", prompt_cache_key="test-conversation")
    sdk = object_of(getattr, chat, "root_async_client")
    assert isinstance(sdk, AsyncOpenAI)
    requests: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "resp_probe",
                "object": "response",
                "created_at": 1,
                "model": "grok-4.7",
                "status": "completed",
                "output": [_REASONING, _CALL] if len(requests) == 1 else [],
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 20},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 4},
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        chat.root_async_client = sdk.with_options(http_client=http)
        bound = chat.bind_tools(  # pyright: ignore[reportUnknownMemberType] — SDK tool schema
            [{"type": "function", "function": _TOOL}]
        )
        message = HumanMessage(content="Look it up.")
        answer = await bound.ainvoke([message])
        assert usage_of(answer) == UsageReading(100, 10, 4, cache_read=20)
        (call,) = answer.tool_calls
        assert call["name"] == "lookup"
        call_id = call["id"]
        assert call_id is not None
        _ = await bound.ainvoke(
            [message, answer, ToolMessage(content="Found it.", tool_call_id=call_id)]
        )

    first, second = requests
    assert str(first.url) == str(second.url) == "https://api.grok.com/v1/responses"
    assert first.headers["authorization"] == f"Bearer {_KEY}"
    assert (
        first.headers["x-grok-conv-id"] == second.headers["x-grok-conv-id"] == "test-conversation"
    )
    payload = _OBJECT.validate_json(first.content)
    assert payload["reasoning"] == {"effort": "low", "summary": "auto"}
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["store"] is False
    assert payload["tools"] == [{"type": "function", **_TOOL}]
    _assert_replayed_tool_turn(second)


def _assert_replayed_tool_turn(request: httpx.Request) -> None:
    inputs = _OBJECT.validate_json(request.content)["input"]
    assert isinstance(inputs, list)
    assert _REASONING in inputs
    assert {
        "type": "function_call_output",
        "call_id": "call_probe",
        "output": "Found it.",
    } in inputs
