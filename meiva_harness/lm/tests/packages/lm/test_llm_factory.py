"""Tests for meiva_harness/lm/factory.py build_chat_model prefix dispatch.

Does not hit API — only verifies the contract: "given the correct model name,
the factory returns the corresponding provider class + correct base_url / api_key
configuration".

deepseek-* uses ChatAnthropic + DeepSeek anthropic-compatible endpoint
(no longer using langchain-deepseek).
"""

from __future__ import annotations

import pytest
from langchain_anthropic import ChatAnthropic

from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model


class TestBuildChatModel:
    def test_claude_prefix_returns_chat_anthropic(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        llm = build_chat_model(
            "claude-opus-5",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.anthropic_api_key.get_secret_value() == "sk-ant-test"

    def test_deepseek_returns_chat_anthropic_with_deepseek_base_url(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """deepseek-* also returns ChatAnthropic, but base_url points to DeepSeek
        anthropic-compatible endpoint, and its plugin reads DEEPSEEK_API_KEY."""
        llm = build_chat_model(
            "deepseek-flash",
            catalog=model_catalog,
            keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(llm, ChatAnthropic)
        # base_url uses DeepSeek instead of the official Anthropic
        assert "deepseek.com" in str(llm.anthropic_api_url)
        # The plugin key is independent from ANTHROPIC_API_KEY.
        assert llm.anthropic_api_key.get_secret_value() == "sk-test-deepseek"

    def test_deepseek_sets_max_tokens_to_model_cap(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """deepseek-* must explicitly set max_tokens — langchain-anthropic's model profile
        only covers claude-*, giving deepseek-* a fallback legacy default of 4096, and extended
        thinking can easily exceed 4096 in a single turn and be truncated.
        Set to DeepSeek Flash documented cap of 384K so the client is no longer the bottleneck;
        setting a high max_tokens has no side effect — max_tokens is the server-side output cap,
        not a budget, and the model only generates the tokens it needs."""
        llm = build_chat_model(
            "deepseek-flash",
            catalog=model_catalog,
            keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
            llm_override="",
            overrides=model_overrides(),
        )
        # isinstance narrow enables pyright to see ChatAnthropic.max_tokens
        # (build_chat_model returns BaseChatModel, the parent doesn't have this field)
        assert isinstance(llm, ChatAnthropic)
        assert llm.max_tokens == 384_000

    def test_claude_sets_max_tokens_from_explicit_table(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """claude-* now explicitly pins max_tokens (_CLAUDE_MAX_TOKENS) just like deepseek —
        langchain-anthropic 1.4.4's profile table didn't include claude-sonnet-5, falling back
        to legacy 4096; thinking tokens count toward max_tokens and guaranteed truncation."""
        llm = build_chat_model(
            "claude-sonnet-5",
            catalog=model_catalog,
            keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.max_tokens == 128_000

    def test_unregistered_claude_model_fails_fast(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """claude models not registered in the registry (build_model_catalog().models) with a max_output_tokens
        raise immediately — do not fall back to langchain's stale profile (unknown id gives 4096)
        which would borrow the wrong cap."""
        with pytest.raises(ValueError, match="Unknown claude model"):
            build_chat_model(
                "claude-sonnet-3-9",
                catalog=model_catalog,
                keys=ProviderKeys({"ANTHROPIC_API_KEY": "sk-ant-test"}),
                llm_override="",
                overrides=model_overrides(),
            )

    def test_deepseek_rejects_unsupported_effort(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        with pytest.raises(ValueError, match="unsupported reasoning effort"):
            build_chat_model(
                "deepseek-flash",
                catalog=model_catalog,
                keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
                llm_override="",
                overrides=model_overrides(reasoning_effort="low"),
            )

    def test_deepseek_reasoning_effort_override_wins(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """Explicit reasoning_effort parameter overrides the resolved effort —
        allowing a caller like syntax repair to lock on max without being dragged down
        by a global config set to a lower effort by some agent."""
        llm = build_chat_model(
            "deepseek-flash",
            reasoning_effort="max",
            catalog=model_catalog,
            keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
            llm_override="",
            overrides=model_overrides(reasoning_effort="high"),
        )
        assert isinstance(llm, ChatAnthropic)
        assert llm.model_kwargs["extra_body"] == {"output_config": {"effort": "max"}}

    def test_claude_missing_api_key_raises(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """Missing ANTHROPIC_API_KEY raises RuntimeError fail-fast — consistent with all other
        provider branches. Previously claude-* lacked this check; ChatAnthropic with no key
        silently hung, the agent process stuck in the LLM call never returning."""
        with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
            build_chat_model(
                "claude-opus-5",
                catalog=model_catalog,
                keys=ProviderKeys({}),
                llm_override="",
                overrides=model_overrides(),
            )

    def test_gemini_enables_include_thoughts(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """gemini-* must set include_thoughts=True — otherwise the model still thinks but returns
        zero thought blocks (live view zero reasoning). When enabled, thoughts are returned as
        `{"type":"thinking","thinking":...}` content blocks, same shape as claude/deepseek,
        reusing the existing streaming/timeline path without a provider branch."""
        from langchain_google_genai import ChatGoogleGenerativeAI

        m = build_chat_model(
            "gemini-3.5-flash",
            catalog=model_catalog,
            keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(m, ChatGoogleGenerativeAI)
        assert m.include_thoughts is True

    def test_gemini_media_args_build(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        """Media-path extras (meiva.understand): media_resolution maps onto the
        Google enum, media_thinking_level wins over the resolved effort, and
        base_url overrides the endpoint. include_thoughts stays at the SDK
        default (None) — the media path never surfaced thought blocks."""
        from google.genai.types import MediaResolution
        from langchain_google_genai import ChatGoogleGenerativeAI

        m = build_chat_model(
            "gemini-3.5-flash",
            media_resolution="high",
            media_thinking_level="low",
            base_url="http://localhost:8080/v1beta",
            catalog=model_catalog,
            keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(m, ChatGoogleGenerativeAI)
        assert m.media_resolution == MediaResolution.MEDIA_RESOLUTION_HIGH
        assert m.thinking_level == "low"
        assert m.base_url == "http://localhost:8080/v1beta"  # type: ignore[reportUnknownMemberType]
        assert m.include_thoughts is None

    def test_gemini_invalid_media_resolution_raises(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        with pytest.raises(ValueError, match="media_resolution"):
            build_chat_model(
                "gemini-3.5-flash",
                media_resolution="ultra",
                catalog=model_catalog,
                keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
                llm_override="",
                overrides=model_overrides(),
            )
