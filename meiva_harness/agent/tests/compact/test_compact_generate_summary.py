"""Compact summary generation tests: `generate_summary` and the compact boundary stamp.

Split from `meiva_harness/agent/tests/test_compact.py`, which holds the shared helpers and the auto-compact hook tests.
"""

from datetime import UTC, datetime

import pytest
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
)

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph.hooks.compact import COMPACTION_INSTRUCTION, generate_summary
from meiva_harness.agent.llm import execute_code
from meiva_harness.agent.llm.errors import LLMStreamCorruptedError, LLMStreamTruncatedError
from meiva_harness.agent.tests.test_compact import make_fake_llm, pinned_slices
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.usage_reading import reading_kwargs


# meiva:note
# A completed compaction call records its provider usage as the agent's own.
#
# The regression this catches is removing usage reporting from the compact path, which is the
# largest individual agent provider call. The billing span that usage feeds is pinned by the
# provider billing tests in `meiva/support/packages/tests/lm/providers`.
def _now() -> datetime:
    return datetime(2026, 8, 17, tzinfo=UTC)


async def test_generate_summary_reports_the_compaction_call_as_agent_usage(
    model_catalog: ModelCatalog, loguru_records: LogRecords
) -> None:
    response = AIMessage(
        content="a complete summary",
        additional_kwargs=reading_kwargs(UsageReading(1_000, 100, cache_read=800)),
    )
    llm = make_fake_llm(response=response)
    slices = pinned_slices({"llm_model": "deepseek-flash"})

    assert (
        await generate_summary(
            [HumanMessage(content="conversation")],
            llm,
            slices,
            agent_id=agent_uuid(211),
            catalog=model_catalog,
            now=_now,
            inputs=TimestampPolicy.off(),
        )
        == "a complete summary"
    )

    [extra] = loguru_records.extras(event="llm_usage")
    assert (extra["model"], extra["usage_kind"]) == ("deepseek-flash", "agent")
    assert (extra["in_total"], extra["out_total"], extra["cache_read"]) == (1_000, 100, 800)


async def test_generate_summary_survives_usage_that_cannot_be_priced(
    model_catalog: ModelCatalog, loguru_records: LogRecords
) -> None:
    response = AIMessage(
        content="a complete summary",
        additional_kwargs=reading_kwargs(Unpriced("bad_usage", "contradictory token counts")),
    )
    summary = await generate_summary(
        [HumanMessage(content="conversation")],
        make_fake_llm(response=response),
        pinned_slices({"llm_model": "deepseek-flash"}),
        agent_id=agent_uuid(211),
        catalog=model_catalog,
        now=_now,
        inputs=TimestampPolicy.off(),
    )
    assert summary == "a complete summary"
    [row] = loguru_records.extras(event="llm_usage")
    assert (row["unpriced"], row["unpriced_cause"]) == (1, "bad_usage")


@pytest.mark.parametrize(
    ("stop_reason", "refusal"),
    [("max_tokens", LLMStreamTruncatedError), ("tool_use", LLMStreamCorruptedError)],
    ids=["truncated", "corrupt"],
)
async def test_a_refused_summary_was_paid_for_and_is_booked_once(
    stop_reason: str,
    refusal: type[Exception],
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    response = AIMessage(
        content="half a summ",
        response_metadata={"model_provider": "anthropic", "stop_reason": stop_reason},
        additional_kwargs=reading_kwargs(UsageReading(1_000, 100)),
    )
    with pytest.raises(refusal):
        await generate_summary(
            [HumanMessage(content="conversation")],
            make_fake_llm(response=response),
            pinned_slices({"llm_model": "deepseek-flash"}),
            agent_id=agent_uuid(211),
            catalog=model_catalog,
            now=_now,
            inputs=TimestampPolicy.off(),
        )
    [row] = loguru_records.extras(event="llm_usage")
    assert (row["source"], row["in_total"], row["out_total"]) == ("compaction", 1_000, 100)


async def test_generate_summary_reuses_conversation_prefix_for_cache():
    """compaction request = main conversation + a final instruction — original SystemMessage kept in place (not replaced with compaction-specific system prompt), bind_tools same as main llm node (tools field participates in prefix rendering); the whole conversation is the prefix of the previous main request, combined they hit the backend prefix cache."""
    sys_msg = SystemMessage(content="<real agent sys prompt>")
    content: list[AnyMessage] = [HumanMessage(content=f"m-{i}") for i in range(5)]

    llm = make_fake_llm()
    await generate_summary(
        [sys_msg, *content],
        llm,
        pinned_slices(),
        agent_id=agent_uuid(211),
        catalog=build_model_catalog(home=meiva_home()),
        now=_now,
        inputs=TimestampPolicy.off(),
    )

    assert llm.bound_tools == [[execute_code]]
    [llm_input] = llm.requests
    assert llm_input[0] is sys_msg  # original object in-place — same byte-for-byte prefix
    assert llm_input[:-1] == [sys_msg, *content]
    assert llm_input[-1].text.startswith(f"<harness-notice>\n{COMPACTION_INSTRUCTION}")


async def test_generate_summary_raises_on_empty_llm_text():
    """LLM returns empty text (e.g., defying instruction only gives tool_call) → RuntimeError —
    empty summary cannot be used to replace history."""
    msgs: list[AnyMessage] = [HumanMessage(content=f"m{i}") for i in range(3)]

    with pytest.raises(RuntimeError, match="no text"):
        await generate_summary(
            msgs,
            make_fake_llm(summary_text=""),
            pinned_slices(),
            agent_id=agent_uuid(211),
            catalog=build_model_catalog(home=meiva_home()),
            now=_now,
            inputs=TimestampPolicy.off(),
        )


async def test_generate_summary_extracts_text_from_block_content():
    """Production provider (thinking enabled) returns block content [thinking, text] —
    summary must be the text block content, not the whole list's repr."""
    msgs: list[AnyMessage] = [HumanMessage(content=f"m{i}") for i in range(3)]
    block_response = AIMessage(
        content=[
            {"type": "thinking", "thinking": "internal reasoning"},
            {"type": "text", "text": "the real summary"},
        ]
    )

    llm = make_fake_llm(response=block_response)
    summary = await generate_summary(
        msgs,
        llm,
        pinned_slices(),
        agent_id=agent_uuid(211),
        catalog=build_model_catalog(home=meiva_home()),
        now=_now,
        inputs=TimestampPolicy.off(),
    )
    assert summary == "the real summary"
