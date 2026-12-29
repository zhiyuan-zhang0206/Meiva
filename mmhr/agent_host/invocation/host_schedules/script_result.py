# meiva:note
# Pure decisions for structured schedule script results, wake target resolution,
# per-host script concurrency throttling, and consecutive-failure circuit breaking.
# The engine shell owns process launch, file IO, inbox delivery, and SQLite writes.

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.host.capabilities.schedule_capability import ScheduleRunResult

from .plan import RunState

__all__ = [
    "AGENT_FAILURE_BREAKER_THRESHOLD",
    "DEFAULT_MAX_CONCURRENT_SCRIPTS",
    "ScriptOutcome",
    "consecutive_failures",
    "decide_script_outcome",
    "resolve_wake_target",
    "should_defer_for_concurrency",
    "should_trip_circuit_breaker",
]

DEFAULT_MAX_CONCURRENT_SCRIPTS: Final[int] = 6
AGENT_FAILURE_BREAKER_THRESHOLD: Final[int] = 5


@dataclass(frozen=True, slots=True)
class ScriptOutcome:
    """Settled outcome of a completed schedule script process."""

    state: RunState
    result: ScheduleRunResult | None = None
    error: str | None = None


def decide_script_outcome(
    *,
    returncode: int | None,
    raw_result: bytes | None,
    read_error: str | None,
) -> ScriptOutcome:
    """Classify one exited script run without ever trusting output on failure.

    A non-zero exit ignores any result file completely so exceptions never trigger
    a wake, stop, or cancel. A zero exit with no result file is equivalent to
    `ScheduleRunResult.noop()` for full compatibility with imperative scripts.
    """
    if returncode != 0:
        return ScriptOutcome(state=RunState.FAILED, error=f"exit status {returncode}")
    if read_error is not None:
        return ScriptOutcome(state=RunState.FAILED, error=f"invalid schedule result: {read_error}")
    if raw_result is None:
        return ScriptOutcome(state=RunState.SUCCEEDED, result=ScheduleRunResult.noop())
    try:
        parsed = ScheduleRunResult.model_validate_json(raw_result)
    except (ValidationError, ValueError) as exc:
        return ScriptOutcome(state=RunState.FAILED, error=f"invalid schedule result: {exc}")
    return ScriptOutcome(state=RunState.SUCCEEDED, result=parsed)


def resolve_wake_target(
    *,
    target_agent_uuid: str | None,
    owner: UUID | None,
    creator_uuid: str | None,
) -> UUID | None:
    """Pick the receiver for `ScheduleRunResult.wake(message)`.

    Priority: explicit `target_agent_uuid` on the row, owning agent UUID for an
    `AgentSchedule`, then `creator_uuid` for a `NodeSchedule`.
    """
    if target_agent_uuid is not None:
        return UUID(target_agent_uuid)
    if owner is not None:
        return owner
    if creator_uuid is not None:
        return UUID(creator_uuid)
    return None


def should_defer_for_concurrency(*, active_scripts: int, max_concurrent: int) -> bool:
    """Return True when launching another script would exceed the per-host cap."""
    return active_scripts >= max_concurrent


def consecutive_failures(states: Sequence[RunState]) -> int:
    """Count consecutive trailing `FAILED` runs from newest (`states[0]`) backwards."""
    count = 0
    for state in states:
        if state is RunState.RUNNING:
            continue
        if state is not RunState.FAILED:
            break
        count += 1
    return count


def should_trip_circuit_breaker(
    *,
    is_agent_schedule: bool,
    states: Sequence[RunState],
    threshold: int = AGENT_FAILURE_BREAKER_THRESHOLD,
) -> bool:
    """Auto-disable only `AgentSchedule` scripts after `threshold` consecutive failures."""
    if not is_agent_schedule:
        return False
    return consecutive_failures(states) >= threshold
