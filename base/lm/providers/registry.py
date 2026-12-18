"""The built-in model providers, listed explicitly, and the catalog they build.

Every provider package under ``base/lm/providers/<vendor>/`` exposes its declarations as
module-level ``PROVIDERS`` (chat) and ``DECISION_PROVIDERS`` tuples in ``provider.py``; this module
is the one place that names them all. All of them are always installed: there is no per-provider
enable switch. A prefix that two providers claim fails at installation with
``ProviderRegistrationError``, and a failed build leaves no partial catalog.
"""

from __future__ import annotations

from pathlib import Path

from base.lm.catalog import CatalogBuilder, ModelCatalog, ProviderContribution
from base.lm.pricing.archive import load_archive
from base.lm.providers.alibaba import provider as alibaba
from base.lm.providers.anthropic import provider as anthropic
from base.lm.providers.deepseek import provider as deepseek
from base.lm.providers.google import provider as google
from base.lm.providers.moonshot import provider as moonshot
from base.lm.providers.openai import provider as openai
from base.lm.providers.typesafe import provider as typesafe
from base.lm.providers.xiaomi import provider as xiaomi
from base.lm.providers.zhipu import provider as zhipu

# The built-in chat providers by owner, the one list both the catalog build and
# `chat_provider_key_envs` read. An owner with no chat model (TypeSafe) lists an empty tuple.
_CHAT_PROVIDERS: dict[str, tuple[ProviderContribution, ...]] = {
    "alibaba": alibaba.PROVIDERS,
    "anthropic": anthropic.PROVIDERS,
    "deepseek": deepseek.PROVIDERS,
    "google": google.PROVIDERS,
    "moonshot": moonshot.PROVIDERS,
    "openai": openai.PROVIDERS,
    "typesafe": (),
    "xiaomi": xiaomi.PROVIDERS,
    "zhipu": zhipu.PROVIDERS,
}


def chat_provider_key_envs() -> frozenset[str]:
    """The API-key variable of every built-in chat provider.

    Read from the static declarations: it needs no home and no catalog build, so the set is the
    same on every host whether or not it runs Native agents.
    """
    return frozenset(
        contribution.binding.key_env
        for contributions in _CHAT_PROVIDERS.values()
        for contribution in contributions
    )


def build_model_catalog(*, home: Path) -> ModelCatalog:
    """Install every built-in provider into a fresh builder and build the immutable catalog.

    ``home`` locates the operator's local decision registrations
    (``configs/lm_typesafe/config.json``), the only provider input that is not source code.
    """
    builder = CatalogBuilder(load_archive())
    decisions = {
        "google": google.DECISION_PROVIDERS,
        "openai": openai.DECISION_PROVIDERS,
        "typesafe": typesafe.decision_providers(home=home),
    }
    for owner, chat in _CHAT_PROVIDERS.items():
        for contribution in chat:
            builder.install(owner, contribution)
        for decision_contribution in decisions.get(owner, ()):
            builder.install_decision(owner, decision_contribution)
    return builder.build()
