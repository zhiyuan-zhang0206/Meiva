from datetime import UTC, datetime
from typing import cast

import httpx2
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph.hooks import compact
from meiva_harness.agent.graph.hooks.tests.scripted_model import ScriptedModel
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog


@pytest.mark.parametrize("provider_cause", [False, True])
async def test_compaction_programming_error_stops_once_without_history_change(
    provider_cause: bool,
    model_catalog: ModelCatalog,
) -> None:
    messages: list[AnyMessage] = [HumanMessage(content="Original history")]
    original = list(messages)
    error = TypeError("summary implementation broke")
    if provider_cause:
        response = httpx2.Response(400, request=httpx2.Request("POST", "https://audit.invalid"))
        error.__cause__ = openai.BadRequestError("rejected", response=response, body=None)
    # meiva:note
    # A second attempt would find a valid summary, so only a single attempt ends in the error.
    llm = cast(
        BaseChatModel,
        ScriptedModel(error, AIMessage(content="summary " * compact.COMPACT_MIN_SUMMARY_CHARS)),
    )

    with pytest.raises(TypeError) as raised:
        await compact.summarize_with_retries(
            messages,
            llm,
            slices=fixture_slices(default_reader=defaults()),
            agent_id=agent_uuid(228),
            catalog=model_catalog,
            now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
            inputs=TimestampPolicy.off(),
            label="auto-compact",
            event="auto_compact",
            minimum_chars=compact.COMPACT_MIN_SUMMARY_CHARS,
            content_count=1,
        )

    assert raised.value is error
    assert messages == original


@pytest.mark.parametrize("first_summary", ["", "short"])
async def test_compaction_keeps_explicit_empty_and_short_summary_recovery(
    first_summary: str,
) -> None:
    messages: list[AnyMessage] = [HumanMessage(content="Original history")]
    expected = "summary " * compact.COMPACT_MIN_SUMMARY_CHARS
    llm = cast(
        BaseChatModel,
        ScriptedModel(AIMessage(content=first_summary), AIMessage(content=expected)),
    )
    slices = fixture_slices(default_reader=defaults())

    result = await compact.summarize_with_retries(
        messages,
        llm,
        slices,
        agent_id=agent_uuid(228),
        catalog=build_model_catalog(home=meiva_home()),
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        inputs=TimestampPolicy.off(),
        label="auto-compact",
        event="auto_compact",
        minimum_chars=compact.COMPACT_MIN_SUMMARY_CHARS,
        content_count=1,
    )

    assert result == expected
    assert messages == [HumanMessage(content="Original history")]
