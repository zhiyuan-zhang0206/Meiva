"""A fake chat provider declaration and the catalog built from declarations, for the provider tests."""

from __future__ import annotations

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.tests.support import fixture_price, price_book_with
from base.lm.pricing import PriceBook
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.compat.stop import StopSpec
from meiva_harness.lm.provider_api import ProviderBinding, ProviderContribution


def fake_provider(
    prefix: str = "testp-",
    display: str = "TestProvider",
    key_env: str = "TESTP_API_KEY",
    vision: bool = False,
    model_vision: bool = False,
    stop_spec: StopSpec | None = None,
    model: str | None = "testp-1",
    superseded_by: str | None = None,
) -> ProviderContribution:
    """One chat provider declaring a single spawnable model under ``prefix``."""
    models = (
        {
            model: ModelSpec(
                provider=prefix.rstrip("-"),
                spawnable=True,
                context_window=200_000,
                knowledge_cutoff="2026-01",
                effort_levels=("low", "high"),
                tuning=ModelTuning(reasoning_effort="high"),
                media_types=frozenset({"image"}) if model_vision else frozenset(),
                superseded_by=superseded_by,
            )
        }
        if model
        else {}
    )
    return ProviderContribution(
        binding=ProviderBinding(
            prefix=prefix,
            display_name=display,
            key_env=key_env,
            build=lambda _ctx: FakeListChatModel(responses=["hello"]),
            vision=vision,
            stop_spec=stop_spec,
        ),
        models=models,
    )


def fake_prices() -> PriceBook:
    """The shipped archive plus one price for every ``test*`` model id."""
    return price_book_with({"test*": fixture_price("test-vendor")})


def install_all(*contributions: ProviderContribution, owner: str = "test") -> CatalogBuilder:
    """A fresh builder with every declaration installed (installation errors propagate)."""
    builder = CatalogBuilder(fake_prices(), DecisionCatalog.of((), fake_prices()))
    for index, contribution in enumerate(contributions):
        builder.install(f"{owner}{index}", contribution)
    return builder


def catalog_of(*contributions: ProviderContribution) -> ModelCatalog:
    return install_all(*contributions).build()
