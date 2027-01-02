from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from base.api_contracts.runtime.agent.agent_contract import Harness

# meiva:link base/lm/harness/docs/background-work.md

EXTERNAL_IDLE_TTL_SECONDS = 30 * 60.0
INTERRUPT_SETTLE_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class ResidentPolicy:
    """How long an idle resident CLI stays open, how many of a harness stay open past that, and how
    long an in-band interrupt may take before the host closes the CLI instead."""

    idle_ttl_seconds: float = EXTERNAL_IDLE_TTL_SECONDS
    interrupt_seconds: float = INTERRUPT_SETTLE_SECONDS
    # A harness that is not named keeps none.
    keep_open: Mapping[Harness, int] = field(default_factory=dict[Harness, int])

    def __post_init__(self) -> None:
        if not self.idle_ttl_seconds >= 0 or self.idle_ttl_seconds == float("inf"):
            raise ValueError("The resident idle TTL must be finite and nonnegative")
        if not 0 < self.interrupt_seconds < float("inf"):
            raise ValueError("The resident interrupt bound must be finite and positive")
        if any(count < 0 for count in self.keep_open.values()):
            raise ValueError("The number of residents kept open must be nonnegative")


@dataclass(frozen=True, slots=True)
class ResidentState:
    agent: UUID
    harness: Harness
    last_used: float
    in_turn: bool
    holds_work: bool


# meiva:note
# A resident is idle when no turn runs in it and its CLI holds no background work (a task, a
# monitor or a pending timer). Only an idle resident past the TTL is closed, and of each harness only
# as many as are open beyond `keep_open`, the longest unused first. Busy residents count as open but
# are never taken to make room. The host records each CLI's memory instead.
# meiva:link base/lm/harness/docs/background-work.md
def evictions(
    residents: Sequence[ResidentState], policy: ResidentPolicy, *, now: float
) -> tuple[UUID, ...]:
    excess = Counter(resident.harness for resident in residents)
    excess.subtract(policy.keep_open)
    closing: list[UUID] = []
    for resident in sorted(residents, key=lambda state: state.last_used):
        idle = not resident.in_turn and not resident.holds_work
        expired = now - resident.last_used >= policy.idle_ttl_seconds
        if idle and expired and excess[resident.harness] > 0:
            excess[resident.harness] -= 1
            closing.append(resident.agent)
    return tuple(closing)
