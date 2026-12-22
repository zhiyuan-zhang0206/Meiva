from __future__ import annotations

from dataclasses import asdict, fields
from typing import Any

import pytest
from langchain_anthropic import ChatAnthropic

from base.api_contracts.harness.model.model_catalog import resolve_setting
from base.host.env.agent_slices import AgentSlices, ModelOverrides
from base.host.env.tests.configuration import defaults, model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva.support.model.overlay_validation import (
    InvalidConfigOverlay,
    validate_config_overlay_shape,
)
from meiva_harness.lm.attach.context_budget import resolve_context_budget
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.tests.packages.default_fields import default_field

_MODEL = "deepseek-flash"

_PINS: dict[str, Any] = {
    "llm_stream_ttft_timeout_seconds": 11.5,
    "llm_stream_total_timeout_seconds": 222.5,
    "llm_stream_inter_chunk_timeout_seconds": 33.5,
    "reasoning_effort": "low",
    "claude_thinking_budget_tokens": 4321,
    "auto_compact_fraction": 0.81,
    "auto_compact_ceiling_tokens": 123_456,
    "compact_reminder_fraction": 0.77,
}


def test_the_pin_table_names_every_overridable_setting() -> None:
    assert set(_PINS) == {field.name for field in fields(ModelOverrides)}


@pytest.mark.parametrize("setting", sorted(_PINS))
def test_an_agent_pin_is_the_resolved_value(setting: str, *, model_catalog: ModelCatalog) -> None:
    overrides = AgentSlices.resolve(
        {setting: _PINS[setting]},
        default_reader=defaults(),
    ).overrides
    assert (
        resolve_setting(
            setting,
            model=_MODEL,
            explicit=asdict(overrides)[setting],
            models=model_catalog.models,
        )
        == _PINS[setting]
    )


@pytest.mark.parametrize("setting", sorted(_PINS))
def test_without_a_pin_the_resolution_is_the_cluster_layering(
    setting: str, *, model_catalog: ModelCatalog
) -> None:
    unpinned = AgentSlices.resolve(
        default_reader=defaults(),
    ).overrides
    expected = resolve_setting(
        setting, model=_MODEL, models=model_catalog.models, explicit=default_field(setting)
    )
    assert (
        resolve_setting(
            setting,
            model=_MODEL,
            explicit=asdict(unpinned)[setting],
            models=model_catalog.models,
        )
        == expected
    )
    assert (
        resolve_setting(
            setting,
            model=_MODEL,
            explicit=asdict(ModelOverrides.from_pins({}))[setting],
            models=model_catalog.models,
        )
        == expected
    )


@pytest.mark.parametrize("setting", sorted(_PINS))
def test_a_pin_of_another_setting_leaves_this_one_alone(
    setting: str, *, model_catalog: ModelCatalog
) -> None:
    other = next(name for name in sorted(_PINS) if name != setting)
    overrides = AgentSlices.resolve(
        {other: _PINS[other]},
        default_reader=defaults(),
    ).overrides
    expected = resolve_setting(
        setting, model=_MODEL, models=model_catalog.models, explicit=default_field(setting)
    )
    assert (
        resolve_setting(
            setting,
            model=_MODEL,
            explicit=asdict(overrides)[setting],
            models=model_catalog.models,
        )
        == expected
    )


def test_an_agent_pin_wins_over_the_cluster_explicit_value(*, model_catalog: ModelCatalog) -> None:
    overrides = AgentSlices.resolve(
        {"reasoning_effort": "low"},
        default_reader=defaults(lm__reasoning_effort="high"),
    ).overrides
    assert (
        resolve_setting(
            "reasoning_effort",
            model=_MODEL,
            explicit=getattr(overrides, "reasoning_effort", None),
            models=model_catalog.models,
        )
        == "low"
    )
    assert (
        resolve_setting(
            "reasoning_effort",
            model=_MODEL,
            models=model_catalog.models,
            explicit="high",
        )
        == "high"
    )


def test_a_setting_outside_the_overrides_ignores_them(*, model_catalog: ModelCatalog) -> None:
    overrides = AgentSlices.resolve(
        _PINS,
        default_reader=defaults(),
    ).overrides
    assert resolve_setting(
        "llm_retry_max_attempts",
        model=_MODEL,
        explicit=getattr(overrides, "llm_retry_max_attempts", None),
        models=model_catalog.models,
    ) == resolve_setting(
        "llm_retry_max_attempts",
        model=_MODEL,
        models=model_catalog.models,
        explicit=default_field("llm_retry_max_attempts"),
    )


def test_the_context_budget_follows_the_agents_thresholds(*, model_catalog: ModelCatalog) -> None:
    plain = resolve_context_budget(
        _MODEL,
        catalog=model_catalog,
        overrides=model_overrides(),
    )
    pinned = resolve_context_budget(
        _MODEL,
        AgentSlices.resolve(
            {"auto_compact_fraction": 0.9, "compact_reminder_fraction": 0.5},
            default_reader=defaults(),
        ).overrides,
        catalog=model_catalog,
    )
    window = plain.max_context_tokens
    assert pinned.hard_compact_tokens == round(0.9 * window)
    assert pinned.soft_compact_tokens == round(0.5 * window)
    assert pinned.hard_compact_tokens != plain.hard_compact_tokens


def test_the_context_budget_follows_the_agents_ceiling(*, model_catalog: ModelCatalog) -> None:
    plain = resolve_context_budget(
        _MODEL,
        catalog=model_catalog,
        overrides=model_overrides(),
    )
    ceiling = plain.hard_compact_tokens // 2
    capped = resolve_context_budget(
        _MODEL,
        AgentSlices.resolve(
            {"auto_compact_ceiling_tokens": ceiling},
            default_reader=defaults(),
        ).overrides,
        catalog=model_catalog,
    )
    assert capped.hard_compact_tokens == ceiling
    assert capped.soft_compact_tokens < plain.soft_compact_tokens


def test_without_overrides_the_context_budget_is_unchanged(*, model_catalog: ModelCatalog) -> None:
    assert resolve_context_budget(
        _MODEL,
        AgentSlices.resolve(
            default_reader=defaults(),
        ).overrides,
        catalog=model_catalog,
    ) == resolve_context_budget(
        _MODEL,
        catalog=model_catalog,
        overrides=model_overrides(),
    )


def test_the_chat_model_is_built_with_the_agents_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
) -> None:
    default = build_chat_model(
        _MODEL,
        catalog=model_catalog,
        keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(default, ChatAnthropic)
    assert default.model_kwargs["extra_body"] == {"output_config": {"effort": "max"}}
    overrides = AgentSlices.resolve(
        {"reasoning_effort": "high"},
        default_reader=defaults(lm__reasoning_effort=None),
    ).overrides
    pinned = build_chat_model(
        _MODEL,
        overrides=overrides,
        catalog=model_catalog,
        keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
        llm_override="",
    )
    assert isinstance(pinned, ChatAnthropic)
    assert pinned.model_kwargs["extra_body"] == {"output_config": {"effort": "high"}}
    unpinned = build_chat_model(
        _MODEL,
        overrides=AgentSlices.resolve(
            default_reader=defaults(lm__reasoning_effort=None),
        ).overrides,
        catalog=model_catalog,
        keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
        llm_override="",
    )
    assert isinstance(unpinned, ChatAnthropic)
    assert unpinned.model_kwargs["extra_body"] == default.model_kwargs["extra_body"]


def test_a_model_built_outside_the_turn_loop_keeps_the_cheaper_cache_write(
    *, model_catalog: ModelCatalog
) -> None:
    one_shot = build_chat_model(
        "claude-sonnet-5",
        catalog=model_catalog,
        keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(one_shot, ChatAnthropic)
    assert one_shot.model_kwargs["cache_control"] == {"type": "ephemeral", "ttl": "5m"}


@pytest.mark.parametrize("ttl", ["5m", "1h"])
def test_an_overlay_may_name_a_cache_lifetime_anthropic_offers(ttl: str) -> None:
    validate_config_overlay_shape({"claude_cache_ttl": ttl})


@pytest.mark.parametrize("ttl", ["30m", "", None, 3600])
def test_an_overlay_with_another_cache_lifetime_is_refused(ttl: object) -> None:
    with pytest.raises(InvalidConfigOverlay, match="must be '5m' or '1h'"):
        validate_config_overlay_shape({"claude_cache_ttl": ttl})


def test_the_chat_model_is_built_with_the_agents_thinking_budget(
    monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
) -> None:
    haiku = "claude-haiku-4-5-20251001"
    off = build_chat_model(
        haiku,
        catalog=model_catalog,
        keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(off, ChatAnthropic)
    assert off.thinking is None
    pinned = build_chat_model(
        haiku,
        overrides=AgentSlices.resolve(
            {"claude_thinking_budget_tokens": 6000},
            default_reader=defaults(lm__claude_thinking_budget_tokens=0, lm__reasoning_effort=None),
        ).overrides,
        catalog=model_catalog,
        keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
        llm_override="",
    )
    assert isinstance(pinned, ChatAnthropic)
    assert pinned.thinking == {"type": "enabled", "budget_tokens": 6000}
    unpinned = build_chat_model(
        haiku,
        overrides=AgentSlices.resolve(
            default_reader=defaults(lm__claude_thinking_budget_tokens=0, lm__reasoning_effort=None),
        ).overrides,
        catalog=model_catalog,
        keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
        llm_override="",
    )
    assert isinstance(unpinned, ChatAnthropic)
    assert unpinned.thinking is None
