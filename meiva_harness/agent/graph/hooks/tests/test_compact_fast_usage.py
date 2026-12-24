from datetime import UTC, datetime
from typing import cast

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph.hooks.compact import generate_summary
from meiva_harness.agent.graph.hooks.tests.scripted_model import ScriptedModel
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.usage_reading import reading_kwargs


async def test_compaction_preserves_fast_accounting_id(loguru_records: LogRecords) -> None:
    slices = AgentSlices.resolve({"llm_model": "gpt-6.1-sol-fast"}, default_reader=defaults())
    response = AIMessage(
        content="summary",
        additional_kwargs=reading_kwargs(UsageReading(100, 10), service="fast"),
    )
    llm = cast(BaseChatModel, ScriptedModel(response))

    summary = await generate_summary(
        [HumanMessage(content="history")],
        llm,
        slices,
        agent_id=agent_uuid(211),
        catalog=build_model_catalog(home=meiva_home()),
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        inputs=TimestampPolicy.off(),
    )

    assert summary == "summary"
    (usage,) = loguru_records.events("llm_usage")
    assert usage["extra"]["model"] == "gpt-6.1-sol-fast"
    # meiva:note
    # The row names the agent whose context is being compacted: this process serves several
    # agents, so an ambient identity is None here and the row would read `unattributed`.
    assert usage["extra"]["agent_id"] == agent_uuid(211)
    assert usage["extra"]["attribution"] == "caller"
    # meiva:note
    # The row says what the call was, so a cost reader never has to infer a compaction from a
    # large uncached input: cold and warm compactions differ by two orders of magnitude in cost
    # while both are the same call.
    assert usage["extra"]["source"] == "compaction"
