# meiva:link meiva/web/docs/web.md

from __future__ import annotations

import random
from collections.abc import Callable, Mapping
from datetime import datetime

from pydantic import SecretStr

from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from meiva.sdk_surface import process_context
from meiva.sdk_surface import settings as sdk_settings
from meiva.web.configs import BraveConfig, DeepSeekFetchConfig, DeepSeekSearchConfig, JinaConfig
from meiva.web.deps import FetchDeps, FetchModel, SearchDeps, reader_provider, search_provider
from meiva.web.errors import FetchError

__all__ = ["fetch_deps", "fetch_deps_for", "search_deps", "search_deps_for"]


# meiva:note
# What every web call is sent with. These are tunables with no operator story, so they live here as
# constants; the provider keys are the providers' own variables (`BRAVE_API_KEY`, `JINA_API_KEY`,
# `DEEPSEEK_API_KEY`) in the launch environment the host builds from the host credentials file.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
SEARCH_PROVIDER = "brave"
SEARCH_TIMEOUT_S = 10.0
BRAVE_SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
BRAVE_MAX_RESULTS = 20
DEEPSEEK_SEARCH_ENDPOINT = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_FETCH_ENDPOINT = "https://api.deepseek.com/v1/tools/fetch"
DEEPSEEK_MAX_RESULTS = 50
DEEPSEEK_QPS = 5.0
FETCH_READER = "jina"
FETCH_TIMEOUT_S = 30.0
JINA_READER_BASE = "https://r.jina.ai/"
FETCH_MODEL = "deepseek-flash"
FETCH_REASONING = "none"
FETCH_RETRY_ATTEMPTS = 1
FETCH_RETRY_DELAY_S = 2.0
FETCH_RETRY_MAX_DELAY_S = 30.0
FETCH_MODEL_TIMEOUT_S = 60.0


def _key(environ: Mapping[str, str], name: str) -> SecretStr | None:
    raw = environ.get(name, "").strip()
    return SecretStr(raw) if raw else None


def _launch_environ() -> Mapping[str, str]:
    return process_context.current_context().require_environ()


# meiva:note
# Both factories take the process generator as a required value: the read policy draws its retry
# jitter from it, so the bundle that carries the endpoints carries the generator too.
def search_deps(*, rng: random.Random) -> SearchDeps:
    return search_deps_for(_launch_environ(), rng=rng)


def search_deps_for(environ: Mapping[str, str], *, rng: random.Random) -> SearchDeps:
    return SearchDeps(
        provider=search_provider(SEARCH_PROVIDER),
        brave=BraveConfig(
            api_key=_key(environ, "BRAVE_API_KEY"),
            endpoint=BRAVE_SEARCH_ENDPOINT,
            timeout_s=SEARCH_TIMEOUT_S,
            max_count=BRAVE_MAX_RESULTS,
        ),
        deepseek=DeepSeekSearchConfig(
            api_key=_key(environ, "DEEPSEEK_API_KEY"),
            endpoint=DEEPSEEK_SEARCH_ENDPOINT,
            timeout_s=SEARCH_TIMEOUT_S,
            max_count=DEEPSEEK_MAX_RESULTS,
            qps=DEEPSEEK_QPS,
        ),
        rng=rng,
    )


def fetch_deps(*, rng: random.Random) -> FetchDeps:
    environ = _launch_environ()
    try:
        catalog = sdk_settings.model_catalog()
        keys = sdk_settings.provider_keys()
        overrides = sdk_settings.model_overrides()
    except RuntimeError as exc:
        raise FetchError(
            "web.fetch requires this SDK installation's model configuration (ModelCatalog), "
            "but it carries none; web.search needs no model"
        ) from exc
    return fetch_deps_for(
        environ,
        catalog=catalog,
        keys=keys,
        overrides=overrides,
        now=sdk_settings.clock().now,
        rng=rng,
    )


def fetch_deps_for(
    environ: Mapping[str, str],
    *,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    overrides: ModelOverrides,
    now: Callable[[], datetime],
    rng: random.Random,
) -> FetchDeps:
    return FetchDeps(
        reader=reader_provider(FETCH_READER),
        jina=JinaConfig(
            api_key=_key(environ, "JINA_API_KEY"),
            reader_base=JINA_READER_BASE,
            timeout_s=FETCH_TIMEOUT_S,
        ),
        deepseek=DeepSeekFetchConfig(
            api_key=_key(environ, "DEEPSEEK_API_KEY"),
            endpoint=DEEPSEEK_FETCH_ENDPOINT,
            timeout_s=FETCH_TIMEOUT_S,
            qps=DEEPSEEK_QPS,
        ),
        fetch_model=FetchModel(
            model=FETCH_MODEL,
            reasoning=FETCH_REASONING,
            retry_attempts=FETCH_RETRY_ATTEMPTS,
            retry_delay_seconds=FETCH_RETRY_DELAY_S,
            retry_max_delay_seconds=FETCH_RETRY_MAX_DELAY_S,
            timeout_seconds=FETCH_MODEL_TIMEOUT_S,
            llm_override="",
            catalog=catalog,
            keys=keys,
            overrides=overrides,
            now=now,
        ),
        rng=rng,
    )
