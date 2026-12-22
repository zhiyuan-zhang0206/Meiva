"""Decision models share the process's model ids and prefixes but never a chat path."""

from __future__ import annotations

import pytest

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.host.env.agent_slices import ModelOverrides
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.tests.support import MODEL, FakeBinding, provider
from base.lm.decision_types import DecisionModelSpec
from base.lm.pricing.archive import load_archive
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.factory import build_chat_model, validate_model_config
from meiva_harness.lm.provider_api import (
    PriceRates,
    ProviderBinding,
    ProviderContribution,
    ProviderRegistrationError,
)
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


def _chat_contribution(prefix: str, model_id: str, vendor: str = "Chat") -> ProviderContribution:
    return ProviderContribution(
        binding=ProviderBinding(
            prefix=prefix,
            display_name=vendor,
            key_env="CHAT_API_KEY",
            build=lambda _ctx: pytest.fail("not built"),
        ),
        models={model_id: ModelSpec(provider=prefix.rstrip("-"), spawnable=False)},
        pricing={
            model_id: PriceRates(
                cache_miss=1.0,
                cache_hit=0.1,
                output=3.0,
                source_url="https://example.com/pricing",
                source_checked_at="2026-10-11",
                vendor="chatvendor",
            )
        },
    )


def _decisions(prefix: str, model_id: str) -> DecisionCatalog:
    spec = DecisionModelSpec(context_window=10)
    return DecisionCatalog.of((provider(FakeBinding({}), prefix=prefix, models={model_id: spec}),))


def test_the_chat_path_rejects_every_decision_id(model_catalog: ModelCatalog) -> None:
    assert model_catalog.decisions.models
    assert not model_catalog.decisions.models.keys() & model_catalog.models.keys()
    for model in model_catalog.decisions.models:
        assert model not in str(model_catalog.supported_models)
        with pytest.raises(ValueError, match="decision model"):
            validate_model_config(model=model, catalog=model_catalog)
        with pytest.raises(ValueError, match="decision model"):
            _ = build_chat_model(
                model,
                catalog=model_catalog,
                keys=inert_keys(model_catalog),
                llm_override="",
                overrides=ModelOverrides.from_pins({}),
            )


def test_a_catalog_reads_the_keys_of_both_kinds() -> None:
    builder = CatalogBuilder(load_archive(), DecisionCatalog.of((provider(FakeBinding({})),)))
    builder.install("chat_plugin", _chat_contribution("chat-", "chat-1"))
    catalog = builder.build()
    assert catalog.key_envs == ("CHAT_API_KEY", "FAKE_API_KEY")
    assert MODEL in catalog.decisions.models


@pytest.mark.parametrize(
    ("chat_prefix", "decision_prefix"),
    [("same-", "same-"), ("same-", "same-deep-"), ("same-deep-", "same-")],
)
def test_a_prefix_overlap_across_vendors_is_rejected(
    chat_prefix: str, decision_prefix: str
) -> None:
    builder = CatalogBuilder(
        load_archive(), _decisions(decision_prefix, f"{decision_prefix}decisions")
    )
    with pytest.raises(ProviderRegistrationError, match="share one prefix namespace"):
        builder.install("chat_plugin", _chat_contribution(chat_prefix, f"{chat_prefix}1"))


def test_one_vendor_may_hold_both_kinds_under_one_prefix_with_distinct_ids() -> None:
    builder = CatalogBuilder(load_archive(), _decisions("same-", "same-1-decisions"))
    builder.install("vendor", _chat_contribution("same-", "same-1", "Fake"))
    assert "same-1" in builder.build().models

    clashing = CatalogBuilder(load_archive(), _decisions("same-", "same-1"))
    with pytest.raises(ProviderRegistrationError, match="already a decision model id"):
        clashing.install("vendor", _chat_contribution("same-", "same-1", "Fake"))
