"""The shipped web-fetch wiring builds a model request its provider accepts."""

from __future__ import annotations

from langchain_anthropic import ChatAnthropic

from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.sdk.web import wiring as fetch_wiring


def test_shipped_web_fetch_config_builds_an_accepted_request(
    *, model_catalog: ModelCatalog
) -> None:
    """The pair `meiva.web.fetch` ships with (deepseek-flash, reasoning none) has to build a
    request the endpoint accepts — that exact pair is what 400'd on every fetch in production."""
    llm = build_chat_model(
        fetch_wiring.FETCH_MODEL,
        reasoning_effort=fetch_wiring.FETCH_REASONING,
        catalog=model_catalog,
        keys=ProviderKeys({"DEEPSEEK_API_KEY": "sk-test-deepseek"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(llm, ChatAnthropic)
    assert "extra_body" not in llm.model_kwargs
    assert llm.thinking == {"type": "disabled"}
