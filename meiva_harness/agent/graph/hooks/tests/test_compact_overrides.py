from __future__ import annotations

from datetime import UTC, datetime

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.lm.usage.reading import UsageReading
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva_harness.agent.graph.hooks.compact import auto_compact_will_fire, compact_reminder_update
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning
from meiva_harness.lm.usage_reading import reading_kwargs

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
        additional_kwargs=reading_kwargs(UsageReading(100, 9)),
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


@pytest.mark.parametrize("model", ["deepseek-flash", "claude-opus-5-6"])
@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        # Tokens of each text as OpenAI's o200k_base counts them, measured once.
        (
            "\u56de\u590d\u5df2\u7ecf\u4ed8\u8d39\uff0c\u8bb0\u8d26\u5931\u8d25\u4e0d\u80fd\u8ba9\u5b83\u4e22\u5931\uff1b\u7b97\u4e0d\u51fa\u4ef7\u683c\u65f6\uff0c\u4fdd\u7559\u539f\u59cb\u6570\u5b57\u548c\u539f\u56e0\u3002",
            29,
        ),
        ("for row in rows:\n    if row.cost_usd is None:\n        unpriced[row.model] += 1\n", 24),
        ("9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", 42),
    ],
    ids=["chinese", "code", "digits"],
)
def test_a_nearly_full_session_whose_replies_have_no_reading_still_compacts(
    text: str, tokens: int, model: str
) -> None:
    # A session stored before readings were kept on the replies: LangChain's own count is not read.
    catalog = build_model_catalog(home=meiva_home())
    window = catalog.models[model].context_window
    assert window is not None
    rounds = 50
    message = text * (window * 95 // 100 // tokens // rounds)
    stored = AIMessage(
        content="ok",
        usage_metadata={"input_tokens": window, "output_tokens": 1, "total_tokens": window + 1},
    )
    history: list[AnyMessage] = [
        part for _ in range(rounds) for part in (HumanMessage(content=message), stored)
    ]
    agent = AgentSlices.resolve({"llm_model": model}, default_reader=defaults())
    assert auto_compact_will_fire(AgentState(messages=history), agent, catalog=catalog)
