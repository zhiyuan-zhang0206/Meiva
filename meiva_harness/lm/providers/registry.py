"""The built-in model providers, listed explicitly, and the catalog they build.

Every provider package under ``base/lm/providers/<vendor>/`` exposes its declarations as
module-level ``PROVIDERS`` (chat) and ``DECISION_PROVIDERS`` tuples in ``provider.py``; this module
is the one place that names them all. All of them are always installed: there is no per-provider
enable switch. A prefix that two providers claim fails at installation with
``ProviderRegistrationError``, and a failed build leaves no partial catalog.
"""

from __future__ import annotations

from pathlib import Path

from base.lm.pricing.archive import load_archive
from meiva_harness.lm.catalog import CatalogBuilder, ModelCatalog
from meiva_harness.lm.providers.alibaba import provider as alibaba
from meiva_harness.lm.providers.anthropic import provider as anthropic
from meiva_harness.lm.providers.deepseek import provider as deepseek
from meiva_harness.lm.providers.google import provider as google
from meiva_harness.lm.providers.moonshot import provider as moonshot
from meiva_harness.lm.providers.openai import provider as openai
from meiva_harness.lm.providers.typesafe import provider as typesafe
from meiva_harness.lm.providers.xiaomi import provider as xiaomi
from meiva_harness.lm.providers.zhipu import provider as zhipu


def build_model_catalog(*, home: Path) -> ModelCatalog:
    """Install every built-in provider into a fresh builder and build the immutable catalog.

    ``home`` locates the user's local decision registrations
    (``configs/lm_typesafe/config.json``), the only provider input that is not source code.
    """
    builder = CatalogBuilder(load_archive())
    for owner, chat, decision in (
        ("alibaba", alibaba.PROVIDERS, ()),
        ("anthropic", anthropic.PROVIDERS, ()),
        ("deepseek", deepseek.PROVIDERS, ()),
        ("google", google.PROVIDERS, google.DECISION_PROVIDERS),
        ("moonshot", moonshot.PROVIDERS, ()),
        ("openai", openai.PROVIDERS, openai.DECISION_PROVIDERS),
        ("typesafe", (), typesafe.decision_providers(home=home)),
        ("xiaomi", xiaomi.PROVIDERS, ()),
        ("zhipu", zhipu.PROVIDERS, ()),
    ):
        for contribution in chat:
            builder.install(owner, contribution)
        for decision_contribution in decision:
            builder.install_decision(owner, decision_contribution)
    return builder.build()
