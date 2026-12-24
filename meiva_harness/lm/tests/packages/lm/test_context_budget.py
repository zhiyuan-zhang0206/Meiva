from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, UsageMetadata

from meiva_harness.lm.attach.context_budget import (
    UnknownModelWindowError,
    latest_input_tokens,
    resolve_context_budget,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


def test_deepseek_budget_is_374k_soft_512k_hard(*, model_catalog: ModelCatalog) -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    budget = resolve_context_budget(
        "deepseek-flash",
        catalog=model_catalog,
    )
    assert budget.max_context_tokens == 1_000_000
    assert budget.soft_compact_tokens == 374_000
    assert budget.hard_compact_tokens == 512_000


def test_fractions_are_configurable(*, model_catalog: ModelCatalog) -> None:
    budget = resolve_context_budget(
        "deepseek-flash",
        catalog=with_compact_tuning(model_catalog, hard=0.5, soft=0.25),
    )
    assert budget.hard_compact_tokens == 500_000
    assert budget.soft_compact_tokens == 250_000


def test_ceiling_caps_the_hard_threshold(*, model_catalog: ModelCatalog) -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    budget = resolve_context_budget(
        "deepseek-flash",
        catalog=with_compact_tuning(model_catalog, hard=0.8, soft=0.6, ceiling=150_000),
    )
    assert budget.hard_compact_tokens == 150_000
    assert budget.soft_compact_tokens == 112_500


def test_soft_stays_below_hard_for_every_spawnable_model(*, model_catalog: ModelCatalog) -> None:
    for models in model_catalog.supported_models.values():
        for model in models:
            budget = resolve_context_budget(
                model,
                catalog=model_catalog,
            )
            assert 0 < budget.soft_compact_tokens < budget.hard_compact_tokens, model
            assert budget.hard_compact_tokens <= budget.max_context_tokens, model


def test_unknown_model_raises(*, model_catalog: ModelCatalog) -> None:
    with pytest.raises(UnknownModelWindowError, match="no-such-model"):
        resolve_context_budget(
            "no-such-model",
            catalog=model_catalog,
        )


def test_latest_input_tokens_reads_most_recent_usage() -> None:
    messages = [
        SystemMessage(content="sys"),
        AIMessage(
            content="a",
            usage_metadata={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
        ),
        HumanMessage(content="hi"),
        AIMessage(
            content="b",
            usage_metadata={"input_tokens": 250, "output_tokens": 9, "total_tokens": 259},
        ),
    ]
    assert latest_input_tokens(messages) == 250


def test_an_unreadable_count_is_no_reading_of_the_window() -> None:
    def reply(tokens_in: int) -> AIMessage:
        usage = UsageMetadata(input_tokens=tokens_in, output_tokens=1, total_tokens=tokens_in + 1)
        return AIMessage(content="x", usage_metadata=usage)

    assert latest_input_tokens([reply(250), HumanMessage(content="y"), reply(-9)]) == 250
    assert latest_input_tokens([reply(-9)]) is None
