from datetime import UTC, datetime

import pytest
from google.genai import types
from google.genai.errors import ClientError
from langchain_core.exceptions import ModelError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.agent_slices import AgentSlices, ModelOverrides
from base.host.env.tests.configuration import defaults
from base.lm.provider_keys import ProviderKeys
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from meiva_harness.agent.graph.llm_stream.stream import stream_message
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.providers.google.tests.gemini_server import GeminiServer
from meiva_harness.lm.usage import log_usage_from_message
from meiva_harness.lm.usage_reading import usage_of


def _gemini_flash(model_catalog: ModelCatalog, server: GeminiServer) -> ChatGoogleGenerativeAI:
    llm = build_chat_model(
        "gemini-3.8-flash",
        catalog=model_catalog,
        keys=ProviderKeys({"GEMINI_API_KEY": "test-not-a-real-key"}),
        llm_override="",
        overrides=ModelOverrides.from_pins(None),
        streaming=True,
        base_url=server.url,
        # The caller books the call, as the turn loop does.
        meter=False,
    )
    assert isinstance(llm, ChatGoogleGenerativeAI)
    return llm


def _gemini_agent() -> AgentSlices:
    return AgentSlices.resolve({"llm_model": "gemini-3.8-flash"}, default_reader=defaults())


def _declared_tool_names(body: dict[str, object]) -> list[str]:
    tools = body["tools"]
    assert is_object_list(tools)
    names: list[str] = []
    for tool in tools:
        assert is_object_dict(tool)
        declarations = tool["functionDeclarations"]
        assert is_object_list(declarations)
        for declaration in declarations:
            assert is_object_dict(declaration)
            name = declaration["name"]
            assert isinstance(name, str)
            names.append(name)
    return names


async def test_google_tool_call_uses_complete_prefix_and_accounts_cache_reads(
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
    gemini_server: GeminiServer,
) -> None:
    llm = _gemini_flash(model_catalog, gemini_server)
    gemini_server.answer(
        types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(role="model", parts=[types.Part(text="summary")]),
                    finish_reason=types.FinishReason.STOP,
                )
            ],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=1000,
                candidates_token_count=100,
                total_token_count=1100,
                cached_content_token_count=200,
            ),
        )
    )

    async def book(reply: AIMessage) -> None:
        log_usage_from_message(
            reply,
            "gemini-3.8-flash",
            catalog=model_catalog,
            now=datetime(2026, 8, 17, tzinfo=UTC),
        )

    response = await stream_message(
        llm,
        [SystemMessage(content="stable system head"), HumanMessage(content="history")],
        agent=_gemini_agent(),
        catalog=model_catalog,
        book=book,
    )
    assert response.text == "summary"
    [request] = gemini_server.received
    assert request.path == "/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse"
    assert "cachedContent" not in request.body
    assert request.body["systemInstruction"] == {"parts": [{"text": "stable system head"}]}
    assert request.body["contents"] == [{"parts": [{"text": "history"}], "role": "user"}]
    assert _declared_tool_names(request.body) == ["execute_code"]
    assert usage_of(response) == UsageReading(1000, 100, cache_read=200)

    [usage] = loguru_records.extras(event="llm_usage")
    assert usage["cache_read"] == 200


async def test_cache_403_has_no_application_recovery(
    model_catalog: ModelCatalog, gemini_server: GeminiServer
) -> None:
    llm = _gemini_flash(model_catalog, gemini_server)
    gemini_server.refuse(403, "CachedContent not found or permission denied", "PERMISSION_DENIED")

    async def never_booked(_reply: AIMessage) -> None:
        raise AssertionError("a refused request has no reply to book")

    with pytest.raises(ModelError) as caught:
        await stream_message(
            llm,
            [SystemMessage(content="head"), HumanMessage(content="history")],
            agent=_gemini_agent(),
            catalog=model_catalog,
            book=never_booked,
        )
    assert isinstance(caught.value.__cause__, ClientError)
    assert caught.value.__cause__.code == 403
    assert len(gemini_server.received) == 1
