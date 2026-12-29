# meiva:link meiva/web/docs/web.md

from __future__ import annotations

import random

from pydantic import SecretStr

from base.lm.provider_keys import ProviderKeys
from meiva.sdk_surface.context import settings as sdk_settings
from meiva.web.configs import BraveConfig, DeepSeekSearchConfig
from meiva.web.deps import SearchDeps, search_provider

__all__ = ["search_deps", "search_deps_for"]


# meiva:note
# What every web call is sent with. These are tunables with no user story, so they live here as
# constants; the provider keys are the providers' own variables (`BRAVE_API_KEY`, `JINA_API_KEY`,
# `DEEPSEEK_API_KEY`) read from the SDK process's one credentials object (the host credentials file
# named by host.json).
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
SEARCH_PROVIDER = "brave"
SEARCH_TIMEOUT_S = 10.0
BRAVE_SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
BRAVE_MAX_RESULTS = 20
DEEPSEEK_SEARCH_ENDPOINT = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_FETCH_ENDPOINT = "https://api.deepseek.com/v1/tools/fetch"
DEEPSEEK_MAX_RESULTS = 50
DEEPSEEK_QPS = 5.0


def optional_secret(keys: ProviderKeys, name: str) -> SecretStr | None:
    raw = keys.get(name).strip()
    return SecretStr(raw) if raw else None


# meiva:note
# Both factories take the process generator as a required value: the read policy draws its retry
# jitter from it, so the bundle that carries the endpoints carries the generator too.
def search_deps(*, rng: random.Random) -> SearchDeps:
    return search_deps_for(sdk_settings.provider_keys(), rng=rng)


def search_deps_for(keys: ProviderKeys, *, rng: random.Random) -> SearchDeps:
    return SearchDeps(
        provider=search_provider(SEARCH_PROVIDER),
        brave=BraveConfig(
            api_key=optional_secret(keys, "BRAVE_API_KEY"),
            endpoint=BRAVE_SEARCH_ENDPOINT,
            timeout_s=SEARCH_TIMEOUT_S,
            max_count=BRAVE_MAX_RESULTS,
        ),
        deepseek=DeepSeekSearchConfig(
            api_key=optional_secret(keys, "DEEPSEEK_API_KEY"),
            endpoint=DEEPSEEK_SEARCH_ENDPOINT,
            timeout_s=SEARCH_TIMEOUT_S,
            max_count=DEEPSEEK_MAX_RESULTS,
            qps=DEEPSEEK_QPS,
        ),
        rng=rng,
    )
