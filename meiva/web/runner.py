# meiva:note
# Run a planned search or fetch batch against the deps, one thread per item up to the plan's
# concurrency, results in input order. DeepSeek request starts of one batch share a rate limiter.

from __future__ import annotations

import asyncio
from typing import assert_never

from base.clock import Timers
from base.host.net.resilience import Policy
from meiva.sdk_surface.operations.batching.batch import run_batch
from meiva.web import brave, deepseek
from meiva.web.deps import SearchDeps, SearchProvider
from meiva.web.plans import SearchPlan
from meiva.web.policy import WEB_READ_POLICY
from meiva.web.transport import RateLimiter
from meiva.web.wire import Hit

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
