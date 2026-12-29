from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.runtime import Runtime

from base.api_contracts.harness.model.operations import ModelFacts
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.paths import meiva_home
from meiva_harness.agent.graph.hooks.compact import (
    auto_compact_will_fire,
    compact_reminder,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.context.extensions import EMPTY, ExtensionRegistry, FeatureContributions
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.catalog import require_model_catalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


def _runtime(
    extensions: ExtensionRegistry = EMPTY, *, hard_ceiling: int = 0
) -> Runtime[HarnessContext]:
    return Runtime(
        context=HarnessContext(
            agent=AgentSlices.resolve(
                {"llm_model": "deepseek-flash"},
                default_reader=defaults(),
            ),
            catalog=with_compact_tuning(
                build_model_catalog(home=meiva_home()), hard=0.4, soft=1e-6, ceiling=hard_ceiling
            ),
            extensions=extensions,
            clock_factory=system_clock,
        )
    )


async def test_contributors_run_once_in_order_and_rearm_in_the_next_window() -> None:
    calls: list[str] = []

    def first(slices: AgentSlices, *, catalog: ModelFacts) -> str:
        assert slices.brain.llm_model == "deepseek-flash"
        assert catalog.models
        calls.append("first")
        return "Persist the accepted commitments."

    def empty(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
        calls.append("empty")
        return ""

    def second(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
        calls.append("second")
        return "Record evidence of observed failures."

    registry = ExtensionRegistry(
        (
            ("fleet", FeatureContributions(compact_reminder_sections=(first, empty))),
            ("evolution", FeatureContributions(compact_reminder_sections=(second,))),
        )
    )
    state = AgentState(messages=[HumanMessage(content="history " * 200)])
    runtime = _runtime(registry)
    result = await compact_reminder(state, runtime, {})
    assert result is not None
    assert calls == ["first", "empty", "second"]
    messages = result["messages"]
    assert is_object_list(messages)
    [note] = messages
    assert isinstance(note, HumanMessage)
    assert isinstance(note.content, str)
    assert "to_user.md" in note.content and "to_do_better.md" in note.content
    assert "[fleet]\nPersist" in note.content
    assert note.content.index("[fleet]") < note.content.index("[evolution]")
    assert note.content.count("[fleet]") == 1
    prepared = state.model_copy(update={"compact": result["compact"]})
    assert await compact_reminder(prepared, runtime, {}) is None
    assert calls == ["first", "empty", "second"]
    next_window = prepared.model_copy(update={"compact": prepared.compact.next_segment()})
    assert await compact_reminder(next_window, runtime, {}) is not None
    assert calls == ["first", "empty", "second"] * 2


async def test_committed_summary_gets_an_ordinary_reply_before_preparation_rearms() -> None:
    runtime = _runtime(hard_ceiling=1)
    state = AgentState(
        messages=[
            SystemMessage(content="standing head"),
            HumanMessage(
                content="summary " * 200, additional_kwargs={"meiva_msg_type": "compact_summary"}
            ),
            HumanMessage(content="new inbound"),
        ]
    )
    agent = runtime.context.require_agent()
    catalog = require_model_catalog(runtime.context.require_catalog())
    assert not auto_compact_will_fire(state, agent, catalog=catalog)
    assert await compact_reminder(state, runtime, {}) is None
    replied = state.model_copy(update={"messages": [*state.messages, AIMessage(content="reply")]})
    assert auto_compact_will_fire(replied, agent, catalog=catalog)
    soft = _runtime()
    assert await compact_reminder(state, soft, {}) is None
    assert await compact_reminder(replied, soft, {}) is not None
