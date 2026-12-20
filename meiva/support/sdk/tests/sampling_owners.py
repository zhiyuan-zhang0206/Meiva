import random
from typing import Any

from base.clock.tests.seeded_rng import seeded_rng
from meiva.support.sdk.call_policy import SamplingPolicy, SamplingPolicyOwner

__all__ = [
    "fixed_sampling_owner",
    "sampling_owner",
    "sampling_owner_over",
]


# meiva:note
# A sampling owner whose policy is the default, drawing its decisions from `rng`: the SDK call
# path under test sees sampling without a configuration read or a file.
def sampling_owner_over(rng: random.Random) -> SamplingPolicyOwner:
    return SamplingPolicyOwner(initial=SamplingPolicy(), rng=rng)


# meiva:note
# `sampling_owner_over` the seeded generator every test shares: repeatable decisions.
def fixed_sampling_owner() -> SamplingPolicyOwner:
    return sampling_owner_over(seeded_rng())


# meiva:note
# A sampling owner serving `policy` from its launch-time configuration.
def sampling_owner(policy: SamplingPolicy, *_args: Any, **_kwargs: Any) -> SamplingPolicyOwner:
    return SamplingPolicyOwner(initial=policy, rng=seeded_rng())


# Compatibility name used by callers that used to name the `.env` file the policy came from.
sampling_owner_serving = sampling_owner
