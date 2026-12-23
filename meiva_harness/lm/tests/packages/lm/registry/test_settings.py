from __future__ import annotations

import pytest

from base.api_contracts.harness.model.model_catalog import (
    ModelSpec,
    ModelTuning,
    explain_setting,
    resolve_setting,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.default_fields import default_field
from meiva_harness.lm.tests.packages.model_catalog import AddModels


def test_explicit_empty_string_beats_per_model_effort(
    add_models: AddModels, *, model_catalog: ModelCatalog
) -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    spec = model_catalog.models["deepseek-flash"]
    tuned = ModelSpec(
        provider=spec.provider,
        spawnable=spec.spawnable,
        context_window=spec.context_window,
        max_output_tokens=spec.max_output_tokens,
        knowledge_cutoff=spec.knowledge_cutoff,
        effort_levels=spec.effort_levels,
        tuning=ModelTuning(reasoning_effort="max"),
    )
    model_catalog = add_models(model_catalog, {"deepseek-flash": tuned})
    assert (
        resolve_setting(
            "reasoning_effort",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "max"
    )
    assert (
        resolve_setting(
            "reasoning_effort",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit="",
        )
        == ""
    )


def test_unknown_setting_fails_fast(*, model_catalog: ModelCatalog) -> None:
    with pytest.raises(AttributeError):
        resolve_setting(
            "no_such_setting",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )
    with pytest.raises(AttributeError):
        resolve_setting(
            "labeler_model",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )


@pytest.mark.parametrize(
    ("explicit", "tuned", "expected_source", "expected_value"),
    [
        (None, None, "shared-default", 0.4),
        (None, 0.9, "model-default", 0.9),
        (0.5, 0.9, "explicit", 0.5),
    ],
)
def test_explain_setting_names_the_winning_layer(
    add_models: AddModels,
    explicit: float | None,
    tuned: float | None,
    expected_source: str,
    expected_value: float,
    *,
    model_catalog: ModelCatalog,
) -> None:
    spec = model_catalog.models["deepseek-flash"]
    model_catalog = add_models(
        model_catalog,
        {
            "deepseek-flash": ModelSpec(
                provider=spec.provider,
                spawnable=spec.spawnable,
                context_window=spec.context_window,
                max_output_tokens=spec.max_output_tokens,
                knowledge_cutoff=spec.knowledge_cutoff,
                effort_levels=spec.effort_levels,
                tuning=ModelTuning(auto_compact_fraction=tuned),
            )
        },
    )
    resolved = explain_setting(
        "auto_compact_fraction",
        model="deepseek-flash",
        explicit=explicit,
        models=model_catalog.models,
    )
    assert (resolved.source, resolved.value) == (expected_source, expected_value)
    assert resolved.shared_default == 0.4
    assert resolved.model_default == tuned
    assert resolved.explicit_value == explicit


def test_reasoning_effort_default_must_stay_within_effort_levels(
    *, model_catalog: ModelCatalog
) -> None:
    from dataclasses import replace

    from base.api_contracts.harness.model import model_catalog as reg

    spec = model_catalog.models["glm-5.3-flash"]
    bad = replace(spec, tuning=replace(spec.tuning, reasoning_effort="ultra"))
    with pytest.raises(RuntimeError, match="outside its effort_levels"):
        reg.validate_spec(
            "glm-5.3-flash", bad, anthropic_protocol=False, prices=model_catalog.prices
        )
