# meiva:note
# The decision models a process can ask, as one immutable value. It is separate from the chat
# model catalog, so no chat path (spawn validation, ``build_chat_model``, the model dropdown) can
# reach a decision model.
# meiva:link base/lm/decision/docs/decision-models.md
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from base.lm.decision_types import DecisionModelSpec
from base.lm.pricing import ModelPrice, PriceBook, plugin_model_price

from .provider import (
    DecisionProviderContribution,
    ProviderRegistrationError,
    prefixes_overlap,
    require_prefix_form,
)


@dataclass(frozen=True)
class DecisionCatalog:
    models: Mapping[str, DecisionModelSpec]
    providers: Mapping[str, DecisionProviderContribution]
    """Providers keyed by their id prefix."""
    prices: PriceBook

    @classmethod
    def of(cls, contributions: Iterable[DecisionProviderContribution]) -> DecisionCatalog:
        """Validate and freeze ``contributions``; the first contract violation raises
        ``ProviderRegistrationError``."""
        models: dict[str, DecisionModelSpec] = {}
        providers: dict[str, DecisionProviderContribution] = {}
        prices: dict[str, ModelPrice] = {}
        for contribution in contributions:
            _check_prefix(contribution, providers)
            _check_models(contribution)
            models.update(contribution.models)
            prices.update(_prices(contribution))
            providers[contribution.prefix] = contribution
        return cls(MappingProxyType(models), MappingProxyType(providers), PriceBook({}, prices))

    @property
    def key_envs(self) -> tuple[str, ...]:
        """The env name of every provider key, each once in declaration order."""
        return tuple(dict.fromkeys(provider.key_env for provider in self.providers.values()))

    def provider_of(self, model: str) -> DecisionProviderContribution:
        """The provider that declares ``model``, which must be one of ``models``."""
        return next(p for p in self.providers.values() if model in p.models)


def _check_prefix(
    contribution: DecisionProviderContribution,
    providers: Mapping[str, DecisionProviderContribution],
) -> None:
    prefix, name = contribution.prefix, contribution.display_name
    require_prefix_form(prefix, name)
    for existing in providers:
        if prefixes_overlap(prefix, existing):
            raise ProviderRegistrationError(
                f"decision provider {name!r}: prefix {prefix!r} overlaps {existing!r}, which is "
                "already claimed; one id must name one provider"
            )


def _check_models(contribution: DecisionProviderContribution) -> None:
    name, prefix = contribution.display_name, contribution.prefix
    if contribution.pricing.keys() != contribution.models.keys():
        raise ProviderRegistrationError(
            f"decision provider {name!r}: every decision model needs exactly one price; "
            f"models {sorted(contribution.models)!r}, priced {sorted(contribution.pricing)!r}"
        )
    for model_id in contribution.models:
        if not model_id.startswith(prefix):
            raise ProviderRegistrationError(
                f"decision provider {name!r}: model id {model_id!r} must start with "
                f"the provider prefix {prefix!r}"
            )


def _prices(contribution: DecisionProviderContribution) -> dict[str, ModelPrice]:
    try:
        return {
            model_id: plugin_model_price(model_id, price, plugin=contribution.display_name)
            for model_id, price in contribution.pricing.items()
        }
    except ValueError as exc:
        raise ProviderRegistrationError(str(exc)) from exc
