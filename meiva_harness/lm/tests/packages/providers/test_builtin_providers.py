from __future__ import annotations

from dataclasses import replace

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.host.env.agent_slices import ModelOverrides
from base.lm.decision.catalog import DecisionCatalog
from base.lm.pricing.archive import load_price_book
from meiva_harness.lm import provider_api
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.compat import stop
from meiva_harness.lm.factory import build_chat_model, provider_key_of_model
from meiva_harness.lm.provider_api import ProviderBinding, ProviderContribution
from meiva_harness.lm.tests.packages.lm.providers.fake_provider import (
    catalog_of,
    fake_prices,
    fake_provider,
    install_all,
)
from meiva_harness.lm.tests.packages.model_catalog import AddBindings, inert_keys


def _install(
    binding: ProviderBinding,
    *,
    models: dict[str, ModelSpec],
    builder: CatalogBuilder | None = None,
) -> CatalogBuilder:
    builder = builder or CatalogBuilder(fake_prices(), DecisionCatalog.of((), fake_prices()))
    builder.install("test", ProviderContribution(binding, models))
    return builder


def test_provider_model_registers_and_builds() -> None:
    catalog = catalog_of(fake_provider())

    assert "testp-1" in catalog.models
    assert "testp-1" in catalog.supported_models["testp"]
    assert catalog.context_windows["testp-1"] == 200_000
    assert catalog.knowledge_cutoffs["testp-1"] == "2026-01"
    assert provider_key_of_model("testp-1", catalog=catalog) == "testp"
    assert "testp-1" in catalog.prices

    llm = build_chat_model(
        "testp-1",
        catalog=catalog,
        keys=inert_keys(catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(llm, FakeListChatModel)
    llm2 = build_chat_model(
        "testp-2",
        catalog=catalog,
        keys=inert_keys(catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(llm2, FakeListChatModel)


def test_bound_build_preserves_fallback_identity_and_effort(
    model_catalog: ModelCatalog, add_bindings: AddBindings
) -> None:
    contexts: list[provider_api.BuildContext] = []

    def _build(ctx: provider_api.BuildContext) -> FakeListChatModel:
        contexts.append(ctx)
        return FakeListChatModel(responses=["hello"])

    binding = provider_api.ProviderBinding(
        prefix="testctx-",
        display_name="Test Context",
        key_env="TESTCTX_API_KEY",
        build=_build,
        effort_levels=("low", "high"),
    )
    catalog = add_bindings(model_catalog, {binding.prefix: binding})

    from meiva_harness.lm.factory import build_chat_model_bound

    catalog = replace(
        catalog,
        models={
            **catalog.models,
            "unavailable-other-provider": ModelSpec(
                provider="unavailable", spawnable=False, unavailable_fallback="testctx-model"
            ),
            "testctx-model": ModelSpec(provider="testctx", spawnable=True),
        },
    )
    client, selected = build_chat_model_bound(
        "unavailable-other-provider",
        media_resolution="high",
        media_thinking_level="low",
        base_url="https://example.com/v1",
        catalog=catalog,
        keys=inert_keys(catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(client, FakeListChatModel)
    assert selected is binding
    assert "unavailable-other-provider" not in model_catalog.models
    assert contexts[0].model == "testctx-model"
    assert len(contexts) == 1
    assert contexts[0].effort_levels == ("low", "high")
    assert contexts[0].media_resolution == "high"
    assert contexts[0].media_thinking_level == "low"
    assert contexts[0].base_url == "https://example.com/v1"


def test_duplicate_prefix_rejected() -> None:
    other = fake_provider(
        prefix="testp-", display="Other", key_env="OTHER_API_KEY", model="testp-other"
    )
    with pytest.raises(provider_api.ProviderRegistrationError, match="already claimed"):
        install_all(fake_provider(), other)


def test_plugin_model_id_must_match_binding_prefix() -> None:
    with pytest.raises(ValueError, match="must start with"):
        _install(
            provider_api.ProviderBinding(
                prefix="testp-",
                display_name="TestProvider",
                key_env="TESTP_API_KEY",
                build=lambda _ctx: FakeListChatModel(responses=["x"]),
            ),
            models={
                "wrong-1": ModelSpec(
                    provider="testp",
                    spawnable=True,
                    context_window=100_000,
                    knowledge_cutoff="2026-01",
                    effort_levels=("low",),
                    tuning=ModelTuning(reasoning_effort="low"),
                )
            },
        )


def test_spawnable_model_without_price_rejected() -> None:
    with pytest.raises(provider_api.ProviderRegistrationError, match="no current price") as excinfo:
        prices = load_price_book()
        CatalogBuilder(prices, DecisionCatalog.of((), prices)).install("test", fake_provider())
    assert "no current price" in str(excinfo.value.__cause__)


def test_stop_spec_registration_reaches_classify_stop() -> None:
    catalog = catalog_of(
        fake_provider(
            prefix="tests-",
            model="tests-1",
            stop_spec=stop.StopSpec(
                "testsdk", "finish_reason", frozenset({"stop"}), frozenset({"length"})
            ),
        )
    )
    from meiva_harness.lm.compat.stop import classify_stop

    category, raw = classify_stop(
        AIMessage(
            content="", response_metadata={"model_provider": "testsdk", "finish_reason": "stop"}
        ),
        stops=catalog.stops,
    )
    assert category.name == "NORMAL" and raw == "stop"
    category, raw = classify_stop(
        AIMessage(
            content="", response_metadata={"model_provider": "testsdk", "finish_reason": "length"}
        ),
        stops=catalog.stops,
    )
    assert category.name == "TRUNCATED"
