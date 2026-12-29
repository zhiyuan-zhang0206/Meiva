# meiva:note
# What each provider needs to be called: its key, endpoint, timeout and result cap, read once from
# configuration. Plain values, so `wire.py` can build a request from them.

from __future__ import annotations

import random
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import SecretStr

from base.lm.provider_keys import ProviderKeys


@dataclass(frozen=True)
class BraveConfig:
    api_key: SecretStr | None
    endpoint: str
    timeout_s: float
    max_count: int


@dataclass(frozen=True)
class DeepSeekSearchConfig:
    api_key: SecretStr | None
    endpoint: str
    timeout_s: float
    max_count: int
    qps: float


@dataclass(frozen=True)
class DeepSeekFetchConfig:
    api_key: SecretStr | None
    endpoint: str
    timeout_s: float
    qps: float


@dataclass(frozen=True)
class JinaConfig:
    api_key: SecretStr | None
    reader_base: str
    timeout_s: float


# meiva:note
# The engine behind `search()`. `search_provider` turns the configured `web_search_provider` text into a member.
class SearchProvider(StrEnum):
    BRAVE = "brave"
    DEEPSEEK = "deepseek"


# meiva:note
# The reader behind `fetch()`. `reader_provider` turns the configured `web_fetch_reader` text into a member.
class ReaderProvider(StrEnum):
    JINA = "jina"
    DEEPSEEK = "deepseek"


def _member[Choice: StrEnum](kind: type[Choice], setting: str, value: object) -> Choice:
    try:
        return kind(value)
    except ValueError:
        choices = ", ".join(member.value for member in kind)
        raise ValueError(f"{setting} must be one of {choices}, got {value!r}") from None


def search_provider(value: object) -> SearchProvider:
    return _member(SearchProvider, "web_search_provider", value)


def reader_provider(value: object) -> ReaderProvider:
    return _member(ReaderProvider, "web_fetch_reader", value)


@dataclass(frozen=True)
class SearchDeps:
    provider: SearchProvider
    brave: BraveConfig
    deepseek: DeepSeekSearchConfig
    # meiva:note
    # The process generator the read policy spreads its retries with, built by the root that owns
    # this process (a seeded one in a test) and passed here rather than read where a request is sent.
    # Two bundles are equal when they read the same configuration: the generator is not a fact of
    # the configuration and compares by identity, so it stays out of equality and out of the repr.
    rng: random.Random = field(compare=False, repr=False)


# meiva:note
# What every web call is sent with. These are tunables with no user story, so they live here as
# constants. Each caller supplies the credentials it received from its process entry point.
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
