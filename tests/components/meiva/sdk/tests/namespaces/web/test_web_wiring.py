"""The shipped web-fetch wiring builds a model request its provider accepts."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from langchain_anthropic import ChatAnthropic

import meiva
from base.api_contracts.harness.arp.jsonl import SDKModelRequest, WebReadRequest
from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from meiva.sdk_surface.context.installation.state import Installation
from meiva.sdk_surface.context.installation.tests.installation_holder import held_installation
from meiva.tests.fixtures.pin_agent import pin_agent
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


def test_sdk_search_uses_the_bound_credentials(
    unit_home: Path, sdk_model_owner: Installation
) -> None:
    pin_agent(7, meiva_home=unit_home)
    with (
        held_installation(replace(sdk_model_owner, provider_keys=ProviderKeys({}))),
        pytest.raises(meiva.web.SearchError, match="BRAVE_API_KEY"),
    ):
        _ = meiva.web.search(["query"])


def test_sdk_fetch_sends_the_validated_plan_to_its_model_endpoint(
    unit_home: Path, sdk_model_owner: Installation
) -> None:
    pin_agent(7, meiva_home=unit_home)
    requests: list[SDKModelRequest] = []

    class Endpoint:
        home = unit_home
        catalog = sdk_model_owner.require_catalog()

        def execute(self, request: SDKModelRequest) -> list[str]:
            requests.append(request)
            return ["answer"]

    targets = [("https://example.com", "Summarize")]
    with held_installation(replace(sdk_model_owner, model_endpoint=Endpoint())):
        assert meiva.web.fetch(targets, max_chars=2_000, effort="high", max_concurrent=2) == [
            "answer"
        ]

    (request,) = requests
    assert isinstance(request, WebReadRequest)
    assert request.targets == tuple(targets)
    assert request.max_chars == 2_000
    assert request.effort == "high"
    assert request.max_concurrent == 2
