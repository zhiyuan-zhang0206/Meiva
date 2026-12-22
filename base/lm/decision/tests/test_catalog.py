from __future__ import annotations

import pytest

from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.provider import ProviderRegistrationError
from base.lm.decision.tests.support import MODEL, FakeBinding, decision_prices, provider
from base.lm.decision_types import DecisionModelSpec
from base.lm.pricing.archive import load_price_book

_SPEC = DecisionModelSpec(context_window=10)


def test_a_catalog_dispatches_each_model_to_its_provider() -> None:
    one = provider(FakeBinding({}))
    two = provider(FakeBinding({}), prefix="other-", key_env="OTHER_KEY", models={"other-1": _SPEC})
    catalog = DecisionCatalog.of((one, two), decision_prices())
    assert catalog.provider_of(MODEL) is one
    assert catalog.provider_of("other-1") is two
    assert catalog.key_envs == (one.key_env, "OTHER_KEY")
    assert MODEL in catalog.prices


@pytest.mark.parametrize("prefix", ["dup-", "dup-deep-", "d"])
def test_overlapping_and_malformed_prefixes_are_rejected(prefix: str) -> None:
    with pytest.raises(ProviderRegistrationError, match=r"overlaps|must end with"):
        _ = DecisionCatalog.of(
            (
                provider(FakeBinding({}), prefix=each, models={f"{each}1": _SPEC})
                for each in ("dup-", prefix)
            ),
            decision_prices(),
        )


def test_every_decision_model_needs_a_price_and_the_prefix() -> None:
    with pytest.raises(ProviderRegistrationError, match="no price in the archive"):
        _ = DecisionCatalog.of((provider(FakeBinding({})),), load_price_book())
    with pytest.raises(ProviderRegistrationError, match="must start with"):
        _ = DecisionCatalog.of(
            (provider(FakeBinding({}), models={"other-1": _SPEC}),), decision_prices()
        )
