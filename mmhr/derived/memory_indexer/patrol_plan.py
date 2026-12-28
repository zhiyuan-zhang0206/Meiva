# meiva:note
# What the patrol loop does after a pass: when the next pass is due and what to say about it.
#
# Values in, a verdict out, so the loop (`daemon.patrol_loop`) only executes it: it has no
# decision of its own between a finished pass and the next wait. An incomplete pass retries
# at the configured fixed back-off while it is under the retry limit. `liveness_ceiling_s` is
# how stale the loop's heartbeat may grow before the daemon counts as wedged.

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = [
    "LIVENESS_SAFETY_MARGIN_S",
    "LIVENESS_TIMEOUT_FLOOR_S",
    "NextPatrol",
    "liveness_ceiling_s",
    "next_patrol",
]

# meiva:note
# The ceiling covers the longest legitimate provider or backend call: a single legitimate call
# can exceed 180s, and several shorter calls can compound. The pass beats before each provider
# and backend call, including commits and deletes, so calls cannot compound in one gap. A
# false kill costs a rebuild; later true-wedge detection costs staleness only, since search
# keeps reading the existing index. The floor is the historic ceiling and preserves the other
# loop branches' slack; the margin covers executor scheduling, local processing and loop
# resumption. Commit calls beat separately; NumPy's 300s upsert allowance has its own shared
# budget and must fit even when a local provider has a short call timeout.
LIVENESS_TIMEOUT_FLOOR_S = 180.0
LIVENESS_SAFETY_MARGIN_S = 30.0


# meiva:note
# The longest stale heartbeat a healthy loop may show, given one provider batch's retry budget.
def liveness_ceiling_s(batch_budget_s: float) -> float:
    return max(LIVENESS_TIMEOUT_FLOOR_S, batch_budget_s + LIVENESS_SAFETY_MARGIN_S)


# meiva:note
# When the next pass is due (`delay_s` after the pass finished) and why: `complete` (a clean
# pass, the normal cadence), `retry` (an incomplete pass, after the fixed retry back-off) or
# `over_limit` (too many incomplete passes in a row, back to the normal cadence).
@dataclass(frozen=True)
class NextPatrol:
    outcome: Literal["complete", "retry", "over_limit"]
    delay_s: float


# meiva:note
# The verdict for a finished pass. `over_limit` is whether the consecutive incomplete-pass
# count passed the retry limit.
def next_patrol(
    *,
    complete: bool,
    over_limit: bool,
    retry_backoff_s: float,
    patrol_interval_s: float,
) -> NextPatrol:
    if complete:
        return NextPatrol("complete", patrol_interval_s)
    if over_limit:
        return NextPatrol("over_limit", patrol_interval_s)
    return NextPatrol("retry", retry_backoff_s)
