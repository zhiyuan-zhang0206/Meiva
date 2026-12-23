"""Decision models share the process's model ids and prefixes but never a chat path."""

from __future__ import annotations

import pytest

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.host.env.agent_slices import ModelOverrides
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.tests.support import FakeBinding, decision_prices, provider
from base.lm.decision_types import DecisionModelSpec
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.provider_api import (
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
    )


def _decisions(prefix: str, model_id: str) -> DecisionCatalog:
    spec = DecisionModelSpec(context_window=10)
    return DecisionCatalog.of(
        (provider(FakeBinding({}), prefix=prefix, models={model_id: spec}),), decision_prices()
    )


def test_the_chat_path_rejects_every_decision_id(model_catalog: ModelCatalog) -> None:
    assert model_catalog.decisions.models
    assert not model_catalog.decisions.models.keys() & model_catalog.models.keys()
    for model in model_catalog.decisions.models:
        assert model not in str(model_catalog.supported_models)
        with pytest.raises(ValueError, match="decision model"):
            _ = build_chat_model(
                model,
                catalog=model_catalog,
                keys=inert_keys(model_catalog),
                llm_override="",
                overrides=ModelOverrides.from_pins({}),
            )


def test_a_prefix_overlap_across_vendors_is_rejected() -> None:
    builder = CatalogBuilder(decision_prices(), _decisions("same-deep-", "same-deep-decisions"))
    with pytest.raises(ProviderRegistrationError, match="share one prefix namespace"):
        builder.install("chat_plugin", _chat_contribution("same-", "same-1"))
