"""SDK-event sampling policy, fixed from the launch environment."""

from __future__ import annotations

import contextlib
import math
import random
from collections.abc import Generator, Mapping

from base.agents.sdk import (
    InertSamplingPolicy as InertSamplingPolicy,
)
from base.agents.sdk import (
    SamplingPolicy as SamplingPolicy,
)
from base.agents.sdk import (
    SamplingPolicyLike as SamplingPolicyLike,
)
from base.agents.sdk import (
    SamplingWorkerLike as SamplingWorkerLike,
)
from base.agents.sdk import (
    check_ratio,
    keep_sample,
)
from base.agents.sdk import (
    policy_from_aliases as policy_from_aliases,
)
from base.log import guard_default_logging


# meiva:note
# The SDK installation's sampling policy and its finite lifetime. `initial` is the launch-delivered
# policy; `rng` is the process root's random generator, which the owner draws each call's sampling
# decision from.
class SamplingPolicyOwner:
    def __init__(self, *, initial: SamplingPolicy, rng: random.Random) -> None:
        guard_default_logging()
        self.rng = rng
        self.value = initial
        self.stopped = False
        self.worker: SamplingWorkerLike | None = None

    def should_sample(self, every: int) -> bool:
        check_ratio(every)
        if every == 1:
            return True
        return keep_sample(every, self.rng.random())

    def read(self) -> SamplingPolicy:
        if self.stopped:
            raise RuntimeError("the SDK sampling owner has stopped")
        return self.value

    def stop(self, timeout: float = 2.0) -> bool:
        """Fence new reads; the fixed policy releases no background work."""
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("SDK sampling stop timeout must be finite and nonnegative")
        self.stopped = True
        return True

    def close(self) -> bool:
        return self.stop()

    @contextlib.contextmanager
    def execution(self) -> Generator[None, None, None]:
        try:
            yield
        finally:
            self.close()


# meiva:note
# The sampling owner of a process whose root has no configuration boot of its own
# (a bare SDK process, an exec child, a CLI verb). The root supplies its launch environment;
# sampling is a per-process value fixed at launch.
def process_sampling_owner(
    rng: random.Random, *, environ: Mapping[str, str]
) -> SamplingPolicyOwner:
    return SamplingPolicyOwner(initial=policy_from_aliases(environ), rng=rng)
