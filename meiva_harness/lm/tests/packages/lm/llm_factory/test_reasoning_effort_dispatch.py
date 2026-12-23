from __future__ import annotations

import pytest
from langchain_anthropic import ChatAnthropic

from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model


class TestReasoningEffortDispatch:
    def test_validation_rejects_unknown_effort(self) -> None:
        from base.api_contracts.harness.model.reasoning_effort import validate_effort

        with pytest.raises(ValueError, match="unknown reasoning effort"):
            validate_effort("higth", ("low", "high"), target="test")

    def test_validation_never_remaps_a_known_effort(self) -> None:
        from base.api_contracts.harness.model.reasoning_effort import validate_effort

        for effort, levels in [
            ("medium", ("low", "high", "max")),
            ("xhigh", ("low", "high", "max")),
            ("none", ("low", "medium", "high")),
        ]:
            with pytest.raises(ValueError, match="unsupported reasoning effort"):
                validate_effort(effort, levels, target="test")

    def test_claude_haiku_effort_field_ignored(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        llm = build_chat_model(
            "claude-haiku-4-5-20251001",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(reasoning_effort="high"),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.effort is None

    def test_haiku_high_effort_opts_in_at_default_budget(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        llm = build_chat_model(
            "claude-haiku-4-5-20251001",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(claude_thinking_budget_tokens=0, reasoning_effort="high"),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.thinking == {"type": "enabled", "budget_tokens": 8192}
        assert llm.effort is None

    def test_haiku_explicit_budget_wins_over_effort(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        llm = build_chat_model(
            "claude-haiku-4-5-20251001",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(
                claude_thinking_budget_tokens=20_000, reasoning_effort="high"
            ),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.thinking == {"type": "enabled", "budget_tokens": 20_000}

    def test_adaptive_caller_display_respected(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
        llm = build_chat_model(
            "claude-sonnet-5",
            thinking={"type": "adaptive", "display": "omitted"},
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.thinking == {"type": "adaptive", "display": "omitted"}

    def test_gemini_effort_maps_to_thinking_level(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        from langchain_google_genai import ChatGoogleGenerativeAI

        m = build_chat_model(
            "gemini-3.5-flash",
            catalog=model_catalog,
            keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
            llm_override="",
            overrides=model_overrides(reasoning_effort="low"),
        )
        assert isinstance(m, ChatGoogleGenerativeAI)
        assert m.thinking_level == "low"

    def test_gemini_thinking_disabled_drops_to_the_lowest_declared_level(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        from langchain_google_genai import ChatGoogleGenerativeAI

        m = build_chat_model(
            "gemini-3.1-pro-preview",
            thinking={"type": "disabled"},
            catalog=model_catalog,
            keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
            llm_override="",
            overrides=model_overrides(reasoning_effort="high"),
        )
        assert isinstance(m, ChatGoogleGenerativeAI)
        assert m.thinking_level == "low"
        assert m.include_thoughts is False
