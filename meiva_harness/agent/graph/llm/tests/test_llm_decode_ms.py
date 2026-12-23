from __future__ import annotations

import time

import pytest
from google.genai.errors import ClientError
from langchain_core.messages import AIMessageChunk, HumanMessage, SystemMessage

from base.host.env.tests.configuration import defaults, fixture_slices
from meiva_harness.agent.graph.llm._stream import stream_llm
from meiva_harness.agent.graph.llm.tests.llm_support import (
    ScriptedModel,
    StubHandler,
    end_turn_chunk,
)
from meiva_harness.agent.llm import execute_code
from meiva_harness.lm.catalog import ModelCatalog


async def test_stream_preserves_prefix_and_does_not_recover_cache_403(
    model_catalog: ModelCatalog,
) -> None:
    failure = ClientError(
        403, {"error": {"message": "CachedContent not found or permission denied"}}
    )
    second_request = [end_turn_chunk("a second request would have streamed this")]
    model = ScriptedModel(scripts=[[AIMessageChunk(content="partial"), failure], second_request])
    chunks: list[AIMessageChunk] = []

    with pytest.raises(ClientError) as caught:
        await stream_llm(
            model,
            [SystemMessage(content="stable head"), HumanMessage(content="conversation")],
            chunks=chunks,
            handler=StubHandler(),
            agent=fixture_slices(default_reader=defaults()),
            catalog=model_catalog,
            monotonic=time.monotonic,
        )

    assert caught.value is failure
    assert [chunk.content for chunk in chunks] == ["partial"]
    assert model.scripts == [second_request]


async def test_stream_binds_the_agent_tool_and_sends_the_complete_prefix(
    model_catalog: ModelCatalog,
) -> None:
    chunks: list[AIMessageChunk] = []

    await stream_llm(
        ScriptedModel(scripts=[["echo"]]),
        [SystemMessage(content="stable head"), HumanMessage(content="conversation")],
        chunks=chunks,
        handler=StubHandler(),
        agent=fixture_slices(default_reader=defaults()),
        catalog=model_catalog,
        monotonic=time.monotonic,
    )

    assert chunks[0].content == f"{(execute_code.name,)}: stable head | conversation"
