# meiva:note
# Run a planned search batch against the deps, one thread per item up to the plan's
# concurrency, results in input order. DeepSeek request starts of one batch share a rate limiter.

from __future__ import annotations

import asyncio
from typing import assert_never

from base.batching.batch import run_batch
from base.clock import Timers
from base.host.net.resilience import Policy
from base.lm.web.config import SearchDeps, SearchProvider
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.http.transport import RateLimiter
from base.lm.web.plans import SearchPlan
from base.lm.web.providers import brave, deepseek
from base.lm.web.providers.wire import Hit

__all__ = ["run_search"]


def run_search(
    plan: SearchPlan,
    deps: SearchDeps,
    *,
    timers: Timers,
    policy: Policy = WEB_READ_POLICY,
) -> list[list[Hit]]:
    pacer = RateLimiter(deps.deepseek.qps, timers=timers)

    def search_one(query: str) -> list[Hit]:
        match deps.provider:
            case SearchProvider.BRAVE:
                return brave.search_one(query, plan.count, deps, policy=policy)
            case SearchProvider.DEEPSEEK:
                return deepseek.search_one(query, plan.count, deps, pacer, policy=policy)
            case _:
                assert_never(deps.provider)

    return asyncio.run(run_batch(plan.queries, search_one, plan.max_concurrent))
