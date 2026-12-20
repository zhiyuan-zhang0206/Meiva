"""Execute a web read and answer batch."""

from __future__ import annotations

import asyncio

from base.clock import Timers
from base.host.net.resilience import Policy
from meiva.sdk_surface.batch import run_batch
from meiva.web.plans import FetchPlan
from meiva.web.policy import WEB_READ_POLICY
from meiva.web.transport import RateLimiter
from meiva_harness.sdk.web import reader
from meiva_harness.sdk.web.deps import FetchDeps


# meiva:note
# The answer step's per-invoke bound lives in the provider client (the chat model's timeout),
# see meiva_harness/sdk/understand/answer.py for why a batch-layer wait_for would not return early. The
# page-read step has its own web fetch timeout.
def run_fetch(
    plan: FetchPlan,
    deps: FetchDeps,
    *,
    timers: Timers,
    policy: Policy = WEB_READ_POLICY,
) -> list[str]:
    pacer = RateLimiter(deps.deepseek.qps, timers=timers)
    return asyncio.run(
        run_batch(
            plan.targets,
            lambda pair: reader.fetch_one(
                pair[0], pair[1], plan.max_chars, plan.effort, deps, pacer, policy=policy
            ),
            plan.max_concurrent,
        )
    )
