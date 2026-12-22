from __future__ import annotations

from dataclasses import asdict
from dataclasses import fields as dataclass_fields

import pytest

from base.api_contracts.harness.model.model_catalog import (
    DEFAULT_TUNING,
    ModelSpec,
    ModelTuning,
    resolve_available_model,
    resolve_setting,
)
from base.host.env.agent_slices import AGENT_SETTING_DEFAULTS
from base.paths import meiva_home
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.default_fields import default_field


def _validate_with(overrides: dict[str, ModelSpec]) -> None:
    from base.api_contracts.harness.model import model_catalog as reg

    catalog = build_model_catalog(home=meiva_home())
    reg.validate_models({**catalog.models, **overrides}, prices=catalog.prices)


# The compaction thresholds are set per model only; no agent setting overrides them.
_MODEL_ONLY = frozenset(
    {"auto_compact_fraction", "auto_compact_ceiling_tokens", "compact_reminder_fraction"}
)


def test_other_tuning_field_names_are_agent_setting_fields() -> None:
    for f in dataclass_fields(ModelTuning):
        if f.name in _MODEL_ONLY:
            assert f.name not in AGENT_SETTING_DEFAULTS
            continue
        assert f.name in AGENT_SETTING_DEFAULTS, (
            f"ModelTuning.{f.name} has no matching agent setting — rename it in "
            f"base/api_contracts/harness/model/model_catalog.py to track the setting field"
        )


def test_default_tuning_is_fully_populated() -> None:
    for name, value in asdict(DEFAULT_TUNING).items():
        assert value is not None, name


def test_stream_total_timeout_resolves_shared_floor_and_explicit_override(
    *, model_catalog: ModelCatalog
) -> None:
    assert (
        resolve_setting(
            "llm_stream_total_timeout_seconds",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )
        == 3600.0
    )

    assert (
        resolve_setting(
            "llm_stream_total_timeout_seconds",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=7200.0,
        )
        == 7200.0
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


def test_superseded_models_stay_spawnable(*, model_catalog: ModelCatalog) -> None:
    for model_id, spec in model_catalog.models.items():
        if spec.superseded_by is None:
            continue
        assert spec.spawnable, model_id
        assert spec.superseded_by in model_catalog.models, model_id


def test_gemini_3_8_flash_is_spawnable_again(*, model_catalog: ModelCatalog) -> None:
    assert "gemini-3.8-flash" in model_catalog.supported_models["gemini"]
    assert "gemini-3.7-flash" in model_catalog.supported_models["gemini"]
    assert (
        resolve_available_model("gemini-3.8-flash", models=model_catalog.models)
        == "gemini-3.8-flash"
    )


@pytest.mark.parametrize(
    "model",
    (
        "deepseek-v4-pro",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "mimo-v2.5-pro-ultraspeed",
    ),
)
def test_retired_model_is_absent_from_registry(model: str, *, model_catalog: ModelCatalog) -> None:
    assert model not in model_catalog.models
    assert all(model not in models for models in model_catalog.supported_models.values())
    assert resolve_available_model(model, models=model_catalog.models) == model


def test_deepseek_flash_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["deepseek-flash"]
    assert spec.provider == "deepseek"
    assert spec.spawnable
    assert spec.context_window == 1_000_000
    assert spec.max_output_tokens == 384_000
    assert spec.knowledge_cutoff == "2026-04"
    assert spec.model_identity == "You are running on DeepSeek Flash."
    assert spec.effort_levels == ("high", "max")
    assert "deepseek-flash" in model_catalog.supported_models["deepseek"]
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
            "auto_compact_fraction",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )
        == 0.512
    )
    assert (
        resolve_setting(
            "compact_reminder_fraction",
            model="deepseek-flash",
            models=model_catalog.models,
            explicit=None,
        )
        == 0.374
    )


def test_gemini_flash_lite_latest_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["gemini-flash-lite-latest"]
    assert spec.provider == "gemini"
    assert spec.spawnable
    assert spec.context_window == 1_048_576
    assert spec.knowledge_cutoff == "2026-03"
    assert spec.effort_levels == ("minimal", "low", "medium", "high")
    assert spec.media_types == frozenset({"image", "pdf", "audio", "video"})
    assert (
        resolve_setting(
            "reasoning_effort",
            model="gemini-flash-lite-latest",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "minimal"
    )


def test_gemini_4_argon_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["gemini-4-argon"]
    assert spec.provider == "gemini"
    assert spec.spawnable
    assert spec.context_window == 1_048_576
    assert spec.knowledge_cutoff == "2026-03"
    assert spec.effort_levels == ("low", "medium", "high")
    assert spec.media_types == frozenset({"image", "pdf", "audio", "video"})
    assert (
        resolve_setting(
            "reasoning_effort",
            model="gemini-4-argon",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "medium"
    )


@pytest.mark.parametrize(
    ("model", "default_effort"),
    (
        ("gemini-4-carbon", "medium"),
        ("gemini-4-hydrogen", "high"),
        ("gemini-4-neon", "high"),
    ),
)
def test_gemini_4_carbon_and_hydrogen_registry_facts(
    model: str, default_effort: str, *, model_catalog: ModelCatalog
) -> None:
    spec = model_catalog.models[model]
    assert spec.provider == "gemini"
    assert spec.spawnable
    assert spec.context_window == 1_048_576
    assert spec.knowledge_cutoff == "2026-03"
    assert spec.effort_levels == ("low", "medium", "high")
    assert spec.media_types == frozenset({"image", "pdf", "audio", "video"})
    assert (
        resolve_setting(
            "reasoning_effort",
            model=model,
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == default_effort
    )


def test_gemini_helium_registry_facts_and_hydrogen_succession(
    *, model_catalog: ModelCatalog
) -> None:
    spec = model_catalog.models["gemini-helium"]
    assert spec.provider == "gemini"
    assert spec.spawnable and spec.superseded_by is None
    assert spec.context_window == 1_048_576
    assert spec.knowledge_cutoff == "2026-03"
    # `xhigh` is Antigravity-only: the native SDK validates up to `high`.
    assert spec.effort_levels == ("minimal", "low", "medium", "high")
    assert spec.tuning.reasoning_effort == "high"
    assert spec.media_types == frozenset({"image", "pdf", "audio", "video"})
    hydrogen = model_catalog.models["gemini-4-hydrogen"]
    assert hydrogen.spawnable
    assert hydrogen.superseded_by == "gemini-helium"


def test_superseded_chain_validation_rejects_self_link(*, model_catalog: ModelCatalog) -> None:
    from dataclasses import replace

    models = model_catalog.models
    with pytest.raises(RuntimeError, match="its own replacement"):
        _validate_with({"glm-5.2": replace(models["glm-5.2"], superseded_by="glm-5.2")})


def test_superseded_chain_validation_rejects_unknown_target(*, model_catalog: ModelCatalog) -> None:
    from dataclasses import replace

    models = model_catalog.models
    with pytest.raises(RuntimeError, match="not in models"):
        _validate_with({"glm-5.2": replace(models["glm-5.2"], superseded_by="glm-9.9")})


def test_superseded_chain_validation_rejects_non_spawnable_target(
    *, model_catalog: ModelCatalog
) -> None:
    from dataclasses import replace

    models = model_catalog.models
    with pytest.raises(RuntimeError, match="not spawnable"):
        _validate_with(
            {
                "gpt-5.6-sol": replace(models["gpt-5.6-sol"], spawnable=False),
                "glm-5.2": replace(models["glm-5.2"], superseded_by="gpt-5.6-sol"),
            }
        )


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


def test_superseded_chain_validation_accepts_valid_link(*, model_catalog: ModelCatalog) -> None:
    from dataclasses import replace

    models = model_catalog.models
    _validate_with({"glm-5.2": replace(models["glm-5.2"], superseded_by="kimi-k3")})


def test_glm_5_3_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["glm-5.3"]
    assert spec.provider == "glm"
    assert spec.spawnable
    assert spec.context_window == 1_000_000
    assert spec.knowledge_cutoff == "2025-12"
    assert spec.effort_levels == ("low", "high", "max")
    assert spec.media_types == frozenset()
    assert (
        resolve_setting(
            "reasoning_effort",
            model="glm-5.3",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "max"
    )
    assert (
        resolve_setting(
            "llm_retry_max_attempts",
            model="glm-5.3",
            models=model_catalog.models,
            explicit=default_field("llm_retry_max_attempts"),
        )
        == 10
    )


def test_glm_5_3_flash_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["glm-5.3-flash"]
    assert spec.provider == "glm"
    assert spec.spawnable
    assert spec.context_window == 1_000_000
    assert spec.knowledge_cutoff == "2025-12"
    assert spec.effort_levels == ("low", "high", "max")
    assert spec.media_types == frozenset({"image"})
    assert (
        resolve_setting(
            "reasoning_effort",
            model="glm-5.3-flash",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "max"
    )
    assert (
        resolve_setting(
            "llm_retry_max_attempts",
            model="glm-5.3-flash",
            models=model_catalog.models,
            explicit=default_field("llm_retry_max_attempts"),
        )
        == 10
    )


def test_glm_5_3_flashx_registry_facts(*, model_catalog: ModelCatalog) -> None:
    spec = model_catalog.models["glm-5.3-flashx"]
    assert spec.provider == "glm"
    assert spec.spawnable
    assert spec.context_window == 1_000_000
    assert spec.knowledge_cutoff == "2025-12"
    assert spec.effort_levels == ("low", "high", "max")
    assert spec.media_types == frozenset({"image"})
    assert (
        resolve_setting(
            "reasoning_effort",
            model="glm-5.3-flashx",
            models=model_catalog.models,
            explicit=default_field("reasoning_effort"),
        )
        == "max"
    )
    assert (
        resolve_setting(
            "llm_retry_max_attempts",
            model="glm-5.3-flashx",
            models=model_catalog.models,
            explicit=default_field("llm_retry_max_attempts"),
        )
        == 10
    )


def test_mimo_v2_6_registry_facts(*, model_catalog: ModelCatalog) -> None:
    for model, spec in (
        ("mimo-v2.6-pro", model_catalog.models["mimo-v2.6-pro"]),
        ("mimo-v2.6-pro-ultraspeed", model_catalog.models["mimo-v2.6-pro-ultraspeed"]),
    ):
        assert spec.provider == "mimo"
        assert spec.spawnable
        assert spec.context_window == 1_000_000
        assert spec.max_output_tokens == 128_000
        assert spec.knowledge_cutoff == "2024-12"
        assert spec.effort_levels == ("none", "high")
        assert (
            resolve_setting(
                "reasoning_effort",
                model=model,
                models=model_catalog.models,
                explicit=default_field("reasoning_effort"),
            )
            == "high"
        )

    assert (
        resolve_setting(
            "llm_retry_max_attempts",
            model="mimo-v2.6-pro",
            models=model_catalog.models,
            explicit=default_field("llm_retry_max_attempts"),
        )
        == 6
    )
    assert (
        resolve_setting(
            "llm_retry_max_attempts",
            model="mimo-v2.6-pro-ultraspeed",
            models=model_catalog.models,
            explicit=default_field("llm_retry_max_attempts"),
        )
        == 10
    )


def test_glm_5_3_series_thinking_cannot_be_disabled(*, model_catalog: ModelCatalog) -> None:
    assert model_catalog.models["glm-5.3"].thinking_always_on
    assert model_catalog.models["glm-5.3-flash"].thinking_always_on
    assert model_catalog.models["glm-5.3-flashx"].thinking_always_on
    assert not model_catalog.models["glm-5.2"].thinking_always_on


def test_image_media_types_match_the_verified_model_matrix(*, model_catalog: ModelCatalog) -> None:
    expected = {
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5-6",
        "claude-haiku-4-5-20251001",
        "claude-haiku-5-5",
        "claude-opus-5",
        "claude-opus-5-fast",
        "claude-opus-5-5",
        "claude-opus-5-5-fast",
        "claude-opus-5-6",
        "claude-fable-5-2-fast",
        "claude-fable-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-flash-lite-latest",
        "gemini-3.1-pro-preview",
        "gpt-6-astra",
        "gpt-6-astra-fast",
        "gpt-6-sol",
        "gpt-6-sol-fast",
        "gpt-6.1-sol",
        "gpt-6.1-sol-fast",
        "gpt-6.1-terra",
        "gpt-6.1-terra-fast",
        "gpt-6.2-sol",
        "gpt-6.2-sol-fast",
        "gpt-6.2-astra",
        "gpt-6.3-astra",
        "gpt-6.2-astra-fast",
        "gpt-6.3-astra-fast",
        "gpt-6-luna",
        "gpt-6-luna-fast",
        "gpt-5.6-sol",
        "gpt-5.6-sol-fast",
        "gpt-5.6-terra",
        "gpt-5.6-terra-fast",
        "gpt-5.6-luna",
        "gpt-5.6-luna-fast",
        "kimi-k3",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed",
        "deepseek-flash",
        "glm-5.3-flash",
        "glm-5.3-flashx",
        "qwen3.8-max",
        "qwen3.8-27b",
        "qwen3.8-flash",
    }
    assert {
        model for model, spec in model_catalog.models.items() if "image" in spec.media_types
    } == expected


def test_qwen_roster_is_exactly_the_three_flat_tier_models(*, model_catalog: ModelCatalog) -> None:
    assert sorted(model_catalog.supported_models["qwen"]) == [
        "qwen3.8-27b",
        "qwen3.8-flash",
        "qwen3.8-max",
    ]


def test_model_ids_match_their_provider_prefix(*, model_catalog: ModelCatalog) -> None:
    for model, spec in model_catalog.models.items():
        assert model.startswith(spec.provider), (model, spec.provider)


def test_user_tone_defaults_have_no_per_model_overrides(*, model_catalog: ModelCatalog) -> None:
    assert DEFAULT_TUNING.prompt_user_tone_enabled is True
    for model, spec in model_catalog.models.items():
        assert spec.tuning.prompt_user_tone_enabled is None, model


def test_sdk_hidden_members_must_be_dotted_paths_under_meiva() -> None:
    with pytest.raises(RuntimeError, match="sdk_hidden_members"):
        _validate_with(
            {"probe": ModelSpec(provider="probe", sdk_hidden_members=frozenset({"self.attach"}))}
        )


def test_sdk_doc_style_must_be_an_identifier() -> None:
    with pytest.raises(RuntimeError, match="sdk_doc_style"):
        _validate_with({"probe": ModelSpec(provider="probe", sdk_doc_style="terse/verbose")})


def test_sdk_help_fields_accept_a_dotted_path_and_a_style() -> None:
    _validate_with(
        {
            "probe": ModelSpec(
                provider="probe",
                sdk_hidden_members=frozenset({"meiva.self.attach"}),
                sdk_doc_style="terse",
            )
        }
    )
