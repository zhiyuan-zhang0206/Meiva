"""Execute a web read and answer batch."""

from __future__ import annotations

from base.batching.targets import TargetFailure, run_targets
from base.clock import Timers
from base.host.net.resilience import Policy
from base.lm.web.http.errors import FetchError
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.http.transport import RateLimiter
from base.lm.web.plans import FetchPlan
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
) -> list[str | TargetFailure]:
    pacer = RateLimiter(deps.deepseek.qps, timers=timers)
    return run_targets(
        plan.targets,
        lambda pair: reader.fetch_one(
            pair[0], pair[1], plan.max_chars, plan.effort, deps, pacer, policy=policy
        ),
        plan.max_concurrent,
        error_type=FetchError,
    )
