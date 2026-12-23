from __future__ import annotations

from dataclasses import fields as dataclass_fields

import pytest

from base.api_contracts.harness.model.model_catalog import (
    ModelSpec,
    ModelTuning,
    resolve_setting,
)
from base.host.env.agent_slices import AGENT_SETTING_DEFAULTS
from base.paths import meiva_home
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog


def _validate_with(overrides: dict[str, ModelSpec]) -> None:
    from base.api_contracts.harness.model import model_catalog as reg

    catalog = build_model_catalog(home=meiva_home())
    reg.validate_models({**catalog.models, **overrides}, prices=catalog.prices)


# The compaction thresholds are set per model only; no agent setting overrides them.
_MODEL_ONLY = frozenset(
    {"auto_compact_fraction", "auto_compact_ceiling_tokens", "compact_reminder_fraction"}
)


def test_deepseek_stall_wave_ttft_default_is_150(*, model_catalog: ModelCatalog) -> None:
    assert (
        resolve_setting(
            "llm_stream_ttft_timeout_seconds",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )
        == 150.0
    )

    assert (
        resolve_setting(
            "llm_stream_ttft_timeout_seconds",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=90.0,
        )
        == 90.0
    )


def test_model_tuned_settings_default_to_none() -> None:
    for f in dataclass_fields(ModelTuning):
        if f.name in _MODEL_ONLY:
            continue
        assert AGENT_SETTING_DEFAULTS[f.name][1] is None, (
            f"agent setting {f.name!r} must leave its default to DEFAULT_TUNING"
        )


def test_every_spawnable_model_has_core_facts(*, model_catalog: ModelCatalog) -> None:
    from base.lm.pricing import rates_at

    for provider, model_list in model_catalog.supported_models.items():
        for model in model_list:
            spec = model_catalog.models[model]
            assert spec.provider == provider
            assert spec.spawnable
            assert spec.context_window is not None
            assert spec.knowledge_cutoff is not None
            assert spec.effort_levels is not None
            assert rates_at(model, input_tokens=0, prices=model_catalog.prices) is not None


def test_superseded_chain_validation_rejects_cycle(*, model_catalog: ModelCatalog) -> None:
    from dataclasses import replace

    models = model_catalog.models
    with pytest.raises(RuntimeError, match="cycle"):
        _validate_with(
            {
                "glm-5.2": replace(models["glm-5.2"], superseded_by="kimi-k3"),
                "kimi-k3": replace(models["kimi-k3"], superseded_by="glm-5.2"),
            }
        )
