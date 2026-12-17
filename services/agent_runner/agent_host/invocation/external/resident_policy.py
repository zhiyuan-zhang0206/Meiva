from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

# meiva:link base/lm/harness/docs/background-work.md

EXTERNAL_IDLE_TTL_SECONDS = 4 * 3600.0
RESIDENT_LIMIT = 32
INTERRUPT_SETTLE_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class ResidentPolicy:
    """How long an idle resident CLI stays open, how many this host keeps, and how long an
    in-band interrupt may take before the host closes the CLI instead."""

    idle_ttl_seconds: float = EXTERNAL_IDLE_TTL_SECONDS
    size: int = RESIDENT_LIMIT
    interrupt_seconds: float = INTERRUPT_SETTLE_SECONDS

    def __post_init__(self) -> None:
        if not self.idle_ttl_seconds >= 0 or self.idle_ttl_seconds == float("inf"):
            raise ValueError("The resident idle TTL must be finite and nonnegative")
        if self.size < 1:
            raise ValueError("The resident bound must keep at least one CLI")
        if not 0 < self.interrupt_seconds < float("inf"):
            raise ValueError("The resident interrupt bound must be finite and positive")


@dataclass(frozen=True, slots=True)
class ResidentState:
    agent: UUID
    last_used: float
    in_turn: bool
    holds_work: bool


# meiva:note
# The policy the agent host applied to its cached runtimes before the host runtime (`evict_runtimes`
# at 3b252f078c). A resident in a turn is never taken. One whose CLI holds background work is not idle
# however long it has been quiet, so the idle TTL skips it, and the size bound takes it last: only when
# no idle resident is left, least recently used first. Input order is least recently used first.
# meiva:link base/lm/harness/docs/background-work.md
def evictions(
    residents: Sequence[ResidentState], policy: ResidentPolicy, *, now: float
) -> tuple[UUID, ...]:
    expired: list[UUID] = []
    idle: list[UUID] = []
    busy: list[UUID] = []
    for resident in sorted(residents, key=lambda state: state.last_used):
        if resident.in_turn:
            continue
        if resident.holds_work:
            busy.append(resident.agent)
        elif resident.last_used < now - policy.idle_ttl_seconds:
            expired.append(resident.agent)
        else:
            idle.append(resident.agent)
    over_capacity = max(0, len(residents) - len(expired) - policy.size)
    return (*expired, *(idle + busy)[:over_capacity])
