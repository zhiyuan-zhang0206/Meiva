"""What a decision-model provider declares."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from base.lm.decision_types import DecisionBinding, DecisionBuildContext, DecisionModelSpec
from base.lm.pricing.catalog import PriceRates


class ProviderRegistrationError(ValueError):
    """A provider declaration violates the registration contract: a malformed, duplicate or
    nested prefix, a model outside its provider's prefix, or a missing or malformed price.

    It fails the whole catalog build; there is no partial catalog.
    """


# meiva:note
# ``prefix`` owns the ids in ``models``, and every model has one entry in ``pricing``.
# ``build(ctx)`` is a pure function of ``ctx`` that raises immediately when the key named by
# ``key_env`` is missing (``ctx.keys.require``), unless ``requires_key=False`` declares an
# optional credential while retaining its secret-delivery channel.
# meiva:link base/lm/decision/docs/decision-models.md
@dataclass(frozen=True)
class DecisionProviderContribution:
    prefix: str
    display_name: str
    key_env: str
    build: Callable[[DecisionBuildContext], DecisionBinding]
    models: Mapping[str, DecisionModelSpec]
    pricing: Mapping[str, PriceRates]
    requires_key: bool = True


def require_prefix_form(prefix: str, provider: str) -> None:
    """Dispatch is ``model.startswith(prefix)``, so a prefix must end at a segment boundary."""
    if not prefix or not prefix.endswith("-"):
        raise ProviderRegistrationError(
            f"provider {provider!r}: prefix {prefix!r} must end with '-' "
            "(e.g. 'foo-'); dispatch is model.startswith(prefix)"
        )


def prefixes_overlap(one: str, other: str) -> bool:
    """Whether a model id could match both prefixes."""
    return one.startswith(other) or other.startswith(one)
