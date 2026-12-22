"""The built-in decision providers, listed explicitly, and the catalog they build."""

from __future__ import annotations

from pathlib import Path

from base.lm.decision.catalog import DecisionCatalog
from base.lm.pricing.archive import load_price_book

from .google.provider import DECISION_PROVIDER as GOOGLE
from .openai.provider import DECISION_PROVIDER as OPENAI
from .typesafe.provider import decision_providers as typesafe_providers


# meiva:note
# `home` locates the user's local decision registrations (`configs/lm_typesafe/config.json`),
# the only provider input that is not source code.
def build_decision_catalog(*, home: Path) -> DecisionCatalog:
    return DecisionCatalog.of((GOOGLE, OPENAI, *typesafe_providers(home=home)), load_price_book())
