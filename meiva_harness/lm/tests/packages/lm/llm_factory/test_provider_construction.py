from __future__ import annotations

import pytest

from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


class TestProviderConstruction:
    def test_kimi_returns_chat_moonshot(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        from langchain_moonshot import ChatMoonshot

        m = build_chat_model(
            "kimi-k3",
            catalog=model_catalog,
            keys=ProviderKeys({"MOONSHOT_API_KEY": "sk-kimi"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(m, ChatMoonshot)
        assert m.model_name == "kimi-k3"
        assert m.stream_usage is True

    def test_unknown_prefix_raises(self, *, model_catalog: ModelCatalog) -> None:
        with pytest.raises(ValueError, match="Unknown model"):
            build_chat_model(
                "llama-3",
                catalog=model_catalog,
                keys=inert_keys(model_catalog),
                llm_override="",
                overrides=model_overrides(),
            )

    def test_qwen_requests_stream_usage(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        from meiva_harness.lm.compat.openai_reasoning import ReasoningContentChatModel

        m = build_chat_model(
            "qwen3.8-max",
            catalog=model_catalog,
            keys=ProviderKeys({"DASHSCOPE_API_KEY": "sk-qwen"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(m, ReasoningContentChatModel)
        assert m.stream_usage is True

    def test_explicit_streaming_false_on_non_kimi(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        from langchain_google_genai import ChatGoogleGenerativeAI

        m = build_chat_model(
            "gemini-3.5-flash",
            streaming=False,
            catalog=model_catalog,
            keys=ProviderKeys({"GEMINI_API_KEY": "k"}),
            llm_override="",
            overrides=model_overrides(),
        )
        assert isinstance(m, ChatGoogleGenerativeAI)
        assert m.disable_streaming is True
