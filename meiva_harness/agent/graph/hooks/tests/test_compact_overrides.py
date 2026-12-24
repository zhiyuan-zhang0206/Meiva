from __future__ import annotations

from datetime import UTC, datetime

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva_harness.agent.graph.hooks.compact import auto_compact_will_fire, compact_reminder_update
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning

_MODEL = "deepseek-flash"
_TINY_FRACTION = 1e-6
_NOW = datetime(2026, 10, 1, tzinfo=UTC)


def _state() -> AgentState:
    messages: list[AnyMessage] = [
        SystemMessage(content="<sys>"),
        *(HumanMessage(content="x" * 1000, id=f"h{i}") for i in range(5)),
    ]
    return AgentState(messages=messages)


def _agent() -> AgentSlices:
    return AgentSlices.resolve({"llm_model": _MODEL}, default_reader=defaults())


def _catalog(
    *, hard: float | None = None, soft: float | None = None, ceiling: int | None = None
) -> ModelCatalog:
    return with_compact_tuning(
        build_model_catalog(home=meiva_home()), hard=hard, soft=soft, ceiling=ceiling
    )


def test_a_short_conversation_is_below_its_models_thresholds() -> None:
    assert not auto_compact_will_fire(
        _state(), _agent(), catalog=build_model_catalog(home=meiva_home())
    )
    assert (
        compact_reminder_update(
            _state(),
            _agent(),
            catalog=build_model_catalog(home=meiva_home()),
            extensions=EMPTY,
            open_questions=[],
            now=_NOW,
            inputs=TimestampPolicy.off(),
        )
        is None
    )


def test_a_model_threshold_that_sits_below_the_conversation_forces_compaction() -> None:
    assert auto_compact_will_fire(_state(), _agent(), catalog=_catalog(ceiling=1))


def test_a_raised_force_threshold_is_what_keeps_a_long_conversation_going() -> None:
    state = _state()
    assert auto_compact_will_fire(state, _agent(), catalog=_catalog(hard=_TINY_FRACTION))
    assert not auto_compact_will_fire(state, _agent(), catalog=_catalog(hard=0.9))


def test_replies_without_usage_do_not_hold_compaction_back() -> None:
    read = AIMessage(
        content="read",
        usage_metadata={"input_tokens": 100, "output_tokens": 9, "total_tokens": 109},
    )
    growth: list[AnyMessage] = [
        message
        for _ in range(5)
        for message in (HumanMessage(content="x" * 1000), AIMessage(content="no usage"))
    ]
    catalog = _catalog(ceiling=1_000)
    question = HumanMessage(content="hi")
    assert not auto_compact_will_fire(
        AgentState(messages=[question, read]), _agent(), catalog=catalog
    )
    assert auto_compact_will_fire(
        AgentState(messages=[question, read, *growth]), _agent(), catalog=catalog
    )
