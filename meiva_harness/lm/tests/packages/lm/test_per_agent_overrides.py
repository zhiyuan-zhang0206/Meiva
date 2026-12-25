from __future__ import annotations

from dataclasses import asdict

import pytest
from langchain_anthropic import ChatAnthropic

from base.api_contracts.harness.model.model_catalog import resolve_setting
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model

_MODEL = "deepseek-flash"


@pytest.mark.parametrize(
    ("setting", "pin"),
    [("llm_stream_ttft_timeout_seconds", 11.5), ("claude_thinking_budget_tokens", 4321)],
)
def test_an_agent_pin_is_the_resolved_value(
    setting: str, pin: float, *, model_catalog: ModelCatalog
) -> None:
    overrides = AgentSlices.resolve(
        {setting: pin},
        default_reader=defaults(),
    ).overrides
    assert (
        resolve_setting(
            setting,
            model=_MODEL,
            explicit=object_mapping(asdict(overrides))[setting],
            models=model_catalog.models,
        )
        == pin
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
