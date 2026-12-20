"""Bind model and page-reader dependencies for the built-in harness."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime

from base.host.env.agent_slices import ModelOverrides
from base.lm.provider_keys import ProviderKeys
from meiva.web.configs import DeepSeekFetchConfig, JinaConfig
from meiva.web.deps import reader_provider
from meiva.web.wiring import DEEPSEEK_FETCH_ENDPOINT, DEEPSEEK_QPS, optional_secret
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.sdk.web.deps import FetchDeps, FetchModel

FETCH_READER = "jina"
FETCH_TIMEOUT_S = 30.0
JINA_READER_BASE = "https://r.jina.ai/"
FETCH_MODEL = "deepseek-flash"
FETCH_REASONING = "none"
FETCH_RETRY_ATTEMPTS = 1
FETCH_RETRY_DELAY_S = 2.0
FETCH_RETRY_MAX_DELAY_S = 30.0
FETCH_MODEL_TIMEOUT_S = 60.0


def fetch_deps_for(
    keys: ProviderKeys,
    *,
    catalog: ModelCatalog,
    overrides: ModelOverrides,
    now: Callable[[], datetime],
    rng: random.Random,
) -> FetchDeps:
    return FetchDeps(
        reader=reader_provider(FETCH_READER),
        jina=JinaConfig(
            api_key=optional_secret(keys, "JINA_API_KEY"),
            reader_base=JINA_READER_BASE,
            timeout_s=FETCH_TIMEOUT_S,
        ),
        deepseek=DeepSeekFetchConfig(
            api_key=optional_secret(keys, "DEEPSEEK_API_KEY"),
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
