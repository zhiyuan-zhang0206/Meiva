from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

# meiva:link meiva_meta_harness/harness/docs/background-work.md

EXTERNAL_IDLE_TTL_SECONDS = 30 * 60.0
INTERRUPT_SETTLE_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class ResidentPolicy:
    """How long an idle resident CLI stays open, and how long an in-band interrupt may take
    before the host closes the CLI instead."""

    idle_ttl_seconds: float = EXTERNAL_IDLE_TTL_SECONDS
    interrupt_seconds: float = INTERRUPT_SETTLE_SECONDS

    def __post_init__(self) -> None:
        if not self.idle_ttl_seconds >= 0 or self.idle_ttl_seconds == float("inf"):
            raise ValueError("The resident idle TTL must be finite and nonnegative")
        if not 0 < self.interrupt_seconds < float("inf"):
            raise ValueError("The resident interrupt bound must be finite and positive")


@dataclass(frozen=True, slots=True)
class ResidentState:
    agent: UUID
    last_used: float
    in_turn: bool
    holds_work: bool


# meiva:note
# A resident is idle when no turn runs in it and its CLI holds no background work (a task, a
# monitor or a pending timer). Only an idle resident past the TTL is closed; there is no count cap,
# so a CLI holding work is never taken to make room. The host records each CLI's memory instead.
# meiva:link meiva_meta_harness/harness/docs/background-work.md
def evictions(
    residents: Sequence[ResidentState], policy: ResidentPolicy, *, now: float
) -> tuple[UUID, ...]:
    return tuple(
        resident.agent
        for resident in sorted(residents, key=lambda state: state.last_used)
        if not resident.in_turn
        and not resident.holds_work
        and resident.last_used < now - policy.idle_ttl_seconds
    )
