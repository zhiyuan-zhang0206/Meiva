from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.host.env.agent_slices import ModelOverrides
from base.lm import pricing
from base.lm.decision.catalog import DecisionCatalog
from base.lm.pricing.archive import load_archive
from base.paths import meiva_home
from meiva_harness.lm import provider_api
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.compat import stop
from meiva_harness.lm.factory import build_chat_model, model_supports_vision, provider_key_of_model
from meiva_harness.lm.provider_api import PriceRates, ProviderBinding, ProviderContribution
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.lm.providers.fake_provider import (
    catalog_of,
    fake_provider,
    install_all,
)
from meiva_harness.lm.tests.packages.model_catalog import AddBindings, inert_keys

_REPO_MODEL_VENDORS = {
    "baseten-bison-1": "baseten",
    "claude-fable-5": "anthropic",
    "claude-fable-5-1": "anthropic",
    "claude-fable-5-2": "anthropic",
    "claude-haiku-4-5-20251001": "anthropic",
    "claude-haiku-5-5": "anthropic",
    "claude-opus-5": "anthropic",
    "claude-opus-5-fast": "anthropic",
    "claude-opus-5-5": "anthropic",
    "claude-opus-5-5-fast": "anthropic",
    "claude-opus-5-6": "anthropic",
    "claude-fable-5-2-fast": "anthropic",
    "claude-sonnet-5": "anthropic",
    "claude-sonnet-5-5": "anthropic",
    "claude-sonnet-5-6": "anthropic",
    "deepseek-flash": "deepseek",
    "drex-max-v1.2": "nace",
    "gemini-3.1-pro-preview": "google",
    "gemini-3.5-flash": "google",
    "gemini-3.7-flash": "google",
    "gemini-3.8-flash": "google",
    "gemini-4-argon": "google",
    "gemini-4-carbon": "google",
    "gemini-4-hydrogen": "google",
    "gemini-4-neon": "google",
    "gemini-helium": "google",
    "gemini-flash-lite-latest": "google",
    "gemini-decision-1": "google",
    "gemini-decision-2": "google",
    "glm-5.2": "zhipu",
    "glm-5.3": "zhipu",
    "glm-5.3-flash": "zhipu",
    "glm-5.3-flashx": "zhipu",
    "gpt-5.6-luna": "openai",
    "gpt-5.6-luna-fast": "openai",
    "gpt-5.6-sol": "openai",
    "gpt-5.6-sol-fast": "openai",
    "gpt-5.6-terra": "openai",
    "gpt-5.6-terra-fast": "openai",
    "gpt-6-astra": "openai",
    "gpt-6-astra-fast": "openai",
    "gpt-6-sol": "openai",
    "gpt-6-sol-fast": "openai",
    "gpt-6.1-sol": "openai",
    "gpt-6.1-sol-fast": "openai",
    "gpt-6.1-terra": "openai",
    "gpt-6.1-terra-fast": "openai",
    "gpt-6.2-astra": "openai",
    "gpt-6.3-astra": "openai",
    "gpt-6.2-astra-fast": "openai",
    "gpt-6.3-astra-fast": "openai",
    "gpt-6.2-sol": "openai",
    "gpt-6.2-sol-fast": "openai",
    "gpt-6-luna": "openai",
    "gpt-6-luna-decisions": "openai",
    "gpt-6-luna-fast": "openai",
    "jev-1.13.0": "typesafe",
    "kimi-k3": "moonshot",
    "kimi-k3.1-pro": "moonshot",
    "kimi-k3.1-pro-highspeed": "moonshot",
    "liquid-d1.2": "liquid",
    "liquid-d1.2-ultra": "liquid",
    "mimo-v2.6-pro": "xiaomi",
    "mimo-v2.6-pro-ultraspeed": "xiaomi",
    "qwen3.8-27b": "alibaba",
    "qwen3.8-flash": "alibaba",
    "qwen3.8-max": "alibaba",
}


def _plugin_prices(model_catalog: ModelCatalog) -> dict[str, pricing.ModelPrice]:
    """Every price a provider declares, chat and decision."""
    return {**model_catalog.prices.plugin, **model_catalog.decisions.prices.plugin}


def test_repo_model_vendor_vocabulary_is_complete(model_catalog: ModelCatalog) -> None:
    assert {*model_catalog.models, *model_catalog.decisions.models} == _REPO_MODEL_VENDORS.keys()
    # meiva:note
    # The archive rows no chat provider overrides. A model retired from a provider keeps its
    # row here: price history survives the ModelSpec.
    assert model_catalog.prices.archive.keys() - model_catalog.decisions.models.keys() == {
        "gemini-embedding-2",
        "deepseek-v4-pro",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "mimo-v2.5-pro",
    }
    assert {
        model: price.vendor for model, price in _plugin_prices(model_catalog).items()
    } == _REPO_MODEL_VENDORS


def test_repo_plugin_prices_equal_archive_at_frozen_instant(
    model_catalog: ModelCatalog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_prices = _plugin_prices(model_catalog)
    archive_raw = json.loads(
        (
            Path(__file__).resolve().parents[5] / "base/lm/pricing/pricing_catalog_archive.json"
        ).read_text()
    )
    archive_models = archive_raw["models"]
    archive_only = pricing.PriceBook(pricing.parse_catalog(archive_raw), {})
    frozen_instant = datetime(2026, 9, 5, tzinfo=UTC)
    assert set(plugin_prices) == _REPO_MODEL_VENDORS.keys()
    for model, plugin_price in plugin_prices.items():
        plugin_rates = plugin_price.rates_at(frozen_instant, input_tokens=0)
        archive_rates = archive_only.rates_at(model, frozen_instant, input_tokens=0)
        assert plugin_rates is not None and archive_rates is not None
        assert plugin_rates.as_tuple() == pytest.approx(archive_rates.as_tuple())
        assert plugin_price.vendor == archive_models[model]["vendor"]
        assert (plugin_price.source_url, plugin_price.source_checked_at.isoformat()) == (
            archive_models[model]["source_url"],
            archive_models[model]["source_checked_at"],
        )


def _install(
    binding: ProviderBinding,
    *,
    models: dict[str, ModelSpec],
    pricing: dict[str, PriceRates],
    builder: CatalogBuilder | None = None,
) -> CatalogBuilder:
    builder = builder or CatalogBuilder(load_archive(), DecisionCatalog.of(()))
    builder.install("test", ProviderContribution(binding, models, pricing))
    return builder


def test_repo_deepseek_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    assert {model for model in catalog.models if model.startswith("deepseek-")} == {
        "deepseek-flash"
    }
    assert set(catalog.supported_models["deepseek"]) == {"deepseek-flash"}
    assert "deepseek-v4-pro" not in catalog.prices.plugin
    assert pricing.model_vendor("deepseek-v4-pro", prices=catalog.prices) == "deepseek"

    from meiva_harness.lm.factory import provider_key_map

    assert provider_key_map(catalog=catalog)["deepseek-"] == ("DeepSeek", "DEEPSEEK_API_KEY")
    binding = catalog.bindings["deepseek-"]
    assert binding.effort_levels == ("high", "max")
    assert binding.anthropic_protocol
    assert not binding.vision
    assert binding.stop_spec is None


def test_repo_google_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    gemini_models = {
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
    }
    assert gemini_models <= catalog.models.keys()
    assert set(catalog.supported_models["gemini"]) == {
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
    }
    assert pricing.model_vendor("gemini-3.8-flash", prices=catalog.prices) == "google"

    from meiva_harness.lm.factory import provider_key_map

    assert provider_key_map(catalog=catalog)["gemini-"] == ("Google", "GEMINI_API_KEY")
    binding = catalog.bindings["gemini-"]
    assert binding.effort_levels == ("minimal", "low", "medium", "high")
    assert not binding.anthropic_protocol
    assert binding.vision
    assert binding.stop_spec == stop.StopSpec(
        "google_genai",
        "finish_reason",
        frozenset({"STOP"}),
        frozenset({"MAX_TOKENS"}),
    )


def test_repo_alibaba_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    qwen_models = {
        "qwen3.8-max",
        "qwen3.8-27b",
        "qwen3.8-flash",
    }
    assert qwen_models <= catalog.models.keys()
    assert set(catalog.supported_models["qwen"]) == qwen_models
    assert pricing.model_vendor("qwen3.8-max", prices=catalog.prices) == "alibaba"

    from meiva_harness.lm.factory import provider_key_map

    assert provider_key_map(catalog=catalog)["qwen"] == ("Alibaba", "DASHSCOPE_API_KEY")
    binding = catalog.bindings["qwen3.8-"]
    assert binding.provider_key == "qwen"
    assert binding.effort_levels == ("none", "high")
    assert not binding.anthropic_protocol
    assert binding.vision
    assert binding.stop_spec is None


def test_repo_zhipu_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    glm_models = {
        "glm-5.2",
        "glm-5.3",
        "glm-5.3-flash",
        "glm-5.3-flashx",
    }
    assert glm_models <= catalog.models.keys()
    assert set(catalog.supported_models["glm"]) == glm_models
    assert pricing.model_vendor("glm-5.2", prices=catalog.prices) == "zhipu"

    from meiva_harness.lm.factory import provider_key_map, provider_key_of_model

    assert provider_key_map(catalog=catalog)["glm-"] == ("Zhipu", "GLM_API_KEY")
    assert provider_key_of_model("glm-5.2", catalog=catalog) == "glm"
    binding = catalog.bindings["glm-"]
    assert binding.prefix == "glm-"
    assert binding.provider_key is None
    assert binding.effort_levels == ("low", "high", "max")
    assert not binding.anthropic_protocol
    assert not binding.vision
    assert binding.stop_spec is None


def test_repo_moonshot_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    assert {"kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"} <= catalog.models.keys()
    assert set(catalog.supported_models["kimi"]) == {
        "kimi-k3",
        "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed",
    }
    from meiva_harness.lm.factory import provider_key_map, provider_key_of_model

    assert provider_key_map(catalog=catalog)["kimi-"] == ("Moonshot", "MOONSHOT_API_KEY")
    for model in ("kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"):
        assert pricing.model_vendor(model, prices=catalog.prices) == "moonshot"
        assert provider_key_of_model(model, catalog=catalog) == "kimi"
    binding = catalog.bindings["kimi-"]
    assert binding.prefix == "kimi-"
    assert binding.provider_key is None
    assert binding.effort_levels == ("low", "high", "max")
    assert not binding.anthropic_protocol
    assert binding.vision
    assert binding.stop_spec == stop.StopSpec(
        "moonshot",
        "finish_reason",
        frozenset({"stop", "tool_calls", "function_call"}),
        frozenset({"length"}),
    )


def _assert_mimo_models_registered_with_pricing_vendor(catalog: ModelCatalog) -> None:
    mimo_models = {
        "mimo-v2.6-pro",
        "mimo-v2.6-pro-ultraspeed",
    }
    assert {model for model in catalog.models if model.startswith("mimo-")} == mimo_models
    assert set(catalog.supported_models["mimo"]) == mimo_models
    # meiva:note
    # Retired upstream on 2026-10-21: no longer spawnable, still priced from the
    # archive row its history lives in.
    assert "mimo-v2.5-pro" not in catalog.models
    assert pricing.model_vendor("mimo-v2.5-pro", prices=catalog.prices) == "xiaomi"


def _assert_mimo_provider_key_and_binding(catalog: ModelCatalog) -> None:
    from meiva_harness.lm.factory import provider_key_map, provider_key_of_model

    assert provider_key_map(catalog=catalog)["mimo-"] == ("Xiaomi", "MIMO_API_KEY")
    assert provider_key_of_model("mimo-v2.6-pro", catalog=catalog) == "mimo"
    binding = catalog.bindings["mimo-"]
    assert binding.prefix == "mimo-"
    assert binding.provider_key is None
    assert binding.effort_levels == ("none", "high")
    assert not binding.anthropic_protocol
    assert not binding.vision
    assert binding.stop_spec is None


def test_repo_xiaomi_provider_registers_complete_contract() -> None:
    catalog = build_model_catalog(home=meiva_home())

    _assert_mimo_models_registered_with_pricing_vendor(catalog)
    _assert_mimo_provider_key_and_binding(catalog)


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


@pytest.mark.parametrize(
    ("price_vendor", "expected"), [("test-vendor", "test-vendor"), (None, None)]
)
def test_plugin_price_vendor_reaches_pricing_lookup(
    price_vendor: str | None, expected: str | None
) -> None:
    catalog = catalog_of(fake_provider(price_vendor=price_vendor))

    assert catalog.prices.plugin["testp-1"].vendor == expected
    assert pricing.model_vendor("testp-1", prices=catalog.prices) == expected
    assert pricing.model_vendor("testp-unpriced", prices=catalog.prices) is None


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


def test_vision_flag_drives_image_gate() -> None:
    catalog = catalog_of(fake_provider(prefix="testv-", model="testv-1", vision=True))

    assert model_supports_vision("testv-unregistered", catalog=catalog)
    assert not model_supports_vision("testp-9", catalog=catalog)


def test_registered_plugin_model_vision_overrides_binding() -> None:
    catalog = catalog_of(
        fake_provider(prefix="testvtrue-", model="testvtrue-1", vision=False, model_vision=True),
        fake_provider(prefix="testvfalse-", model="testvfalse-1", vision=True, model_vision=False),
    )

    assert model_supports_vision("testvtrue-1", catalog=catalog)
    assert not model_supports_vision("testvfalse-1", catalog=catalog)


def test_duplicate_prefix_rejected() -> None:
    other = fake_provider(
        prefix="testp-", display="Other", key_env="OTHER_API_KEY", model="testp-other"
    )
    with pytest.raises(provider_api.ProviderRegistrationError, match="already claimed"):
        install_all(fake_provider(), other)


def test_nested_prefix_rejected() -> None:
    first = _install(
        provider_api.ProviderBinding(
            prefix="testp-",
            display_name="TestProvider",
            key_env="TESTP_API_KEY",
            build=lambda _ctx: FakeListChatModel(responses=["x"]),
        ),
        models={},
        pricing={},
    )
    with pytest.raises(ValueError, match="nests inside"):
        _install(
            builder=first,
            binding=provider_api.ProviderBinding(
                prefix="testp-sub-",
                display_name="Sub",
                key_env="SUB_API_KEY",
                build=lambda _ctx: FakeListChatModel(responses=["x"]),
            ),
            models={
                "testp-sub-1": ModelSpec(
                    provider="testp-sub",
                    spawnable=True,
                    context_window=100_000,
                    knowledge_cutoff="2026-01",
                    effort_levels=("low",),
                    tuning=ModelTuning(reasoning_effort="low"),
                )
            },
            pricing={
                "testp-sub-1": provider_api.PriceRates(
                    cache_miss=1.0,
                    cache_hit=0.1,
                    output=2.0,
                    source_url="https://example.com/pricing",
                    source_checked_at="2026-08-22",
                )
            },
        )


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
            pricing={
                "wrong-1": provider_api.PriceRates(
                    cache_miss=1.0,
                    cache_hit=0.1,
                    output=2.0,
                    source_url="https://example.com/pricing",
                    source_checked_at="2026-08-22",
                )
            },
        )


def test_plugin_price_must_name_registered_model() -> None:
    with pytest.raises(ValueError, match="unregistered models"):
        _install(
            provider_api.ProviderBinding(
                prefix="testp-",
                display_name="TestProvider",
                key_env="TESTP_API_KEY",
                build=lambda _ctx: FakeListChatModel(responses=["x"]),
            ),
            models={},
            pricing={
                "testp-1": provider_api.PriceRates(
                    cache_miss=1.0,
                    cache_hit=0.1,
                    output=2.0,
                    source_url="https://example.com/pricing",
                    source_checked_at="2026-08-22",
                )
            },
        )


def test_spawnable_model_without_price_rejected() -> None:
    with pytest.raises(provider_api.ProviderRegistrationError, match="no current price") as excinfo:
        install_all(fake_provider(with_price=False))
    assert "no current price" in str(excinfo.value.__cause__)


def test_model_validation_failure_leaves_the_builder_retryable() -> None:
    binding = provider_api.ProviderBinding(
        prefix="testp-",
        display_name="TestProvider",
        key_env="TESTP_API_KEY",
        build=lambda _ctx: FakeListChatModel(responses=["x"]),
    )
    price = provider_api.PriceRates(
        cache_miss=1.0,
        cache_hit=0.1,
        output=3.0,
        source_url="https://example.com/pricing",
        source_checked_at="2026-08-22",
    )
    invalid = ModelSpec(provider="testp", spawnable=True)
    builder = CatalogBuilder(load_archive(), DecisionCatalog.of(()))

    with pytest.raises(provider_api.ProviderRegistrationError, match="missing registry facts"):
        _install(binding, models={"testp-1": invalid}, pricing={"testp-1": price}, builder=builder)

    assert not builder.has_bindings

    valid = ModelSpec(
        provider="testp",
        spawnable=True,
        context_window=200_000,
        knowledge_cutoff="2026-01",
        effort_levels=("low", "high"),
        tuning=ModelTuning(reasoning_effort="high"),
    )
    _install(binding, models={"testp-1": valid}, pricing={"testp-1": price}, builder=builder)
    catalog = builder.build()

    assert "testp-1" in catalog.prices.plugin
    assert catalog.models["testp-1"] == valid
    assert catalog.bindings["testp-"] == binding


def test_build_revalidates_cross_model_constraints() -> None:
    builder = install_all(fake_provider(superseded_by="testp-missing"))

    with pytest.raises(RuntimeError, match="not in models"):
        builder.build()

    with pytest.raises(RuntimeError):
        builder.build()


@pytest.mark.parametrize(
    ("cache_miss", "source_checked_at", "error"),
    [
        (math.nan, "2026-08-22", "finite and non-negative"),
        (1.0, "2026-8-22", "source_checked_at"),
    ],
)
def test_plugin_price_validation(cache_miss: float, source_checked_at: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        pricing.plugin_model_price(
            "invalid-plugin-price",
            PriceRates(
                cache_miss=cache_miss,
                cache_hit=0.1,
                output=3.0,
                source_url="https://example.com/pricing",
                source_checked_at=source_checked_at,
            ),
        )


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
