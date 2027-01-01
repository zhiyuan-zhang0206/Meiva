"""The built-in chat-model providers, listed explicitly, and the catalog they build.

Every provider package under ``meiva_harness/lm/providers/<vendor>/`` exposes its declarations as
a module-level ``PROVIDERS`` tuple in ``provider.py``; this module is the one place that names them
all. All of them are always installed: there is no per-provider enable switch. A prefix that two
providers claim fails at installation with ``ProviderRegistrationError``, and a failed build leaves
no partial catalog. Decision models come from ``base/lm/decision/providers/registry.py``.
"""

from __future__ import annotations

from pathlib import Path

from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.pricing.archive import load_price_book
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.providers.alibaba import provider as alibaba
from meiva_harness.lm.providers.anthropic import provider as anthropic
from meiva_harness.lm.providers.deepseek import provider as deepseek
from meiva_harness.lm.providers.google import provider as google
from meiva_harness.lm.providers.grok import provider as grok
from meiva_harness.lm.providers.moonshot import provider as moonshot
from meiva_harness.lm.providers.openai import provider as openai
from meiva_harness.lm.providers.xiaomi import provider as xiaomi
from meiva_harness.lm.providers.zhipu import provider as zhipu


def build_model_catalog(*, home: Path) -> ModelCatalog:
    """Install every built-in provider into a fresh builder and build the immutable catalog.

    ``home`` locates the user's local decision registrations.
    """
    builder = CatalogBuilder(load_price_book(), build_decision_catalog(home=home))
    for owner, contributions in (
        ("alibaba", alibaba.PROVIDERS),
        ("anthropic", anthropic.PROVIDERS),
        ("deepseek", deepseek.PROVIDERS),
        ("google", google.PROVIDERS),
        ("grok", grok.PROVIDERS),
        ("moonshot", moonshot.PROVIDERS),
        ("openai", openai.PROVIDERS),
        ("xiaomi", xiaomi.PROVIDERS),
        ("zhipu", zhipu.PROVIDERS),
    ):
        for contribution in contributions:
            builder.install(owner, contribution)
    return builder.build()
