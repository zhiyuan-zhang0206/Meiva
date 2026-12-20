"""Stop plans for the PTY shell adapter's service, sweep and direct-child paths."""

from dataclasses import replace
from enum import StrEnum

from base.host.env.process_lifecycle import (
    ProcessKind,
    StopPlan,
    StopRequest,
    StopTarget,
    stop_plan,
)
from base.native_process.stop_timing import STOP_PTY_SWEEP_GRACE_S, STOP_SHORT_GRACE_S

_SIGHUP = 1


class PtyStop(StrEnum):
    SERVICE = "service"
    SWEEP = "sweep"
    REAP = "reap"


def pty_stop_plan(operation: PtyStop | str) -> StopPlan:
    """Resolve the PTY-specific stop budgets over the agent-shell plan."""
    plan = replace(stop_plan(ProcessKind.AGENT_SHELL), signal=_SIGHUP)
    match PtyStop(operation):
        case PtyStop.SERVICE:
            return replace(plan, grace_s=STOP_SHORT_GRACE_S)
        case PtyStop.SWEEP:
            return replace(plan, grace_s=STOP_PTY_SWEEP_GRACE_S, kill_wait_s=STOP_SHORT_GRACE_S)
        case PtyStop.REAP:
            return replace(
                plan,
                request=StopRequest.NONE,
                grace_s=STOP_SHORT_GRACE_S,
                kill_wait_s=STOP_SHORT_GRACE_S,
                target=StopTarget.PID,
            )
