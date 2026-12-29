# meiva:note
# The DeepSeek Search and Fetch tools: build each request, send it paced by the batch's rate
# limiter, and return the hits or the page.
# meiva:link meiva/web/docs/providers.md

from __future__ import annotations

import random

from base.host.net.resilience import Policy
from base.lm.web.config import DeepSeekFetchConfig, SearchDeps
from base.lm.web.http import transport
from base.lm.web.http.errors import FetchError, SearchError
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.providers import deepseek_wire, wire

__all__ = ["read_page", "search_one"]


def search_one(
    query: str,
    count: int,
    deps: SearchDeps,
    pacer: transport.RateLimiter,
    *,
    policy: Policy = WEB_READ_POLICY,
) -> list[wire.Hit]:
    config = deps.deepseek
    data = transport.send_json(
        deepseek_wire.deepseek_search_request(config, query, count),
        timeout_s=config.timeout_s,
        label="DeepSeek Search",
        error_type=SearchError,
        provider_json=True,
        pacer=pacer,
        rng=deps.rng,
        policy=policy,
    )
    return deepseek_wire.deepseek_search_hits(data)


def read_page(
    url: str,
    max_chars: int,
    config: DeepSeekFetchConfig,
    rng: random.Random,
    pacer: transport.RateLimiter,
    *,
    policy: Policy = WEB_READ_POLICY,
) -> wire.Page:
    data = transport.send_json(
        deepseek_wire.deepseek_fetch_request(config, url),
        timeout_s=config.timeout_s,
        label="DeepSeek Fetch",
        error_type=FetchError,
        provider_json=True,
        pacer=pacer,
        rng=rng,
        policy=policy,
    )
    return deepseek_wire.deepseek_page(data, url, max_chars)
