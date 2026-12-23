from __future__ import annotations

import pytest
from langchain_anthropic import ChatAnthropic

from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model


class TestClaudeAlwaysOnBuilds:
    def test_claude_always_on_ignores_disabled_thinking(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        model_catalog: ModelCatalog,
    ) -> None:
        llm = build_chat_model(
            "claude-opus-5-5",
            thinking={"type": "disabled"},
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.effort == "medium"
        assert llm.thinking == {"type": "adaptive", "display": "summarized"}


class TestHaiku55Builds:
    def test_default_adaptive_thinking_ignores_manual_budget(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        llm = build_chat_model(
            "claude-haiku-5-5",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(claude_thinking_budget_tokens=4096),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.max_tokens == 128_000
        assert llm.effort == "medium"
        assert llm.thinking == {"type": "adaptive", "display": "summarized"}
