# meiva:note
# The decision half of one poll beat: stop on cancel or deadline. `_subprocess._poll_child` reads
# the beat's values and carries out the decision. Cancel outranks the deadline on the same beat.
# meiva:link meiva_harness/agent/graph/exec/docs/exec.md

from __future__ import annotations

from enum import Enum


class Stop(Enum):
    CANCEL = "cancel"
    DEADLINE = "deadline"


def poll_stop(*, now: float, deadline: float, cancel_requested: bool) -> Stop | None:
    return Stop.CANCEL if cancel_requested else Stop.DEADLINE if now > deadline else None
