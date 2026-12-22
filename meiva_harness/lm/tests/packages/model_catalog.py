"""Explicit immutable catalog fixtures for model consumers."""

from collections.abc import Callable, Mapping
from dataclasses import replace

import pytest

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.lm.pricing import PriceBook
from base.lm.provider_keys import ProviderKeys
from base.paths import meiva_home
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.provider_api import ProviderBinding
from meiva_harness.lm.providers.registry import build_model_catalog

__all__ = ["inert_keys", "model_catalog", "with_compact_tuning"]

AddModels = Callable[[ModelCatalog, Mapping[str, ModelSpec]], ModelCatalog]
AddBindings = Callable[[ModelCatalog, Mapping[str, ProviderBinding]], ModelCatalog]
SetPrices = Callable[[ModelCatalog, PriceBook], ModelCatalog]


# meiva:note
# An inert key for every provider of `catalog`, so a test can select any registered model.
def inert_keys(catalog: ModelCatalog) -> ProviderKeys:
    return ProviderKeys(dict.fromkeys(catalog.key_envs, "sk-test"))


def with_compact_tuning(
    catalog: ModelCatalog,
    *,
    hard: float | None = None,
    soft: float | None = None,
    ceiling: int | None = None,
) -> ModelCatalog:
    """Return a catalog whose every model declares the given compaction thresholds."""
    return replace(
        catalog,
        models={
            name: replace(
                spec,
                tuning=replace(
                    spec.tuning,
                    auto_compact_fraction=hard,
                    compact_reminder_fraction=soft,
                    auto_compact_ceiling_tokens=ceiling,
                ),
            )
            for name, spec in catalog.models.items()
        },
    )


@pytest.fixture
def model_catalog() -> ModelCatalog:
    """A catalog the test owns and passes to its consumers."""
    return build_model_catalog(home=meiva_home())


@pytest.fixture
def add_models() -> AddModels:
    """Return a catalog containing the supplied model rows."""

    def add(catalog: ModelCatalog, models: Mapping[str, ModelSpec]) -> ModelCatalog:
        return replace(catalog, models={**catalog.models, **models})

    return add


@pytest.fixture
def add_bindings() -> AddBindings:
    """Return a catalog containing the supplied bindings."""

    def add(catalog: ModelCatalog, bindings: Mapping[str, ProviderBinding]) -> ModelCatalog:
        return replace(catalog, bindings={**catalog.bindings, **bindings})

    return add


@pytest.fixture
def set_prices() -> SetPrices:
    """Return a catalog using the supplied price book."""
    return lambda catalog, prices: replace(catalog, prices=prices)
