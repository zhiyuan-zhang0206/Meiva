# meiva:note
# The decisions of `HostScheduleEngine`: the shape of a trigger, the instant its next slot is
# computed after (`triggers.py` does the calendar arithmetic), whether a due schedule fires,
# waits or skips a slot, and how a script run that was observed ends. Values in, decisions out;
# the engine shell reads the databases and processes and executes what these functions return.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "MIN_INTERVAL_SECONDS",
    "FireDecision",
    "RunObservation",
    "RunOutcome",
    "RunState",
    "RunVerdict",
    "ScheduleTrigger",
    "catch_up_base",
    "decide_fire",
    "retry_after",
    "settle_run",
]

MIN_INTERVAL_SECONDS: Final[int] = 30
_RETRY_BASE: Final[timedelta] = timedelta(seconds=30)
_RETRY_CAP: Final[timedelta] = timedelta(minutes=30)

type TriggerKind = Literal["at", "cron", "every"]


# meiva:note
# When a schedule fires: once at `run_at`, on a cron expression read in `timezone`, or every
# `interval_seconds`. The zone is always an IANA name stored on the schedule; nothing here
# defaults it, so a later change of the host's zone never moves a stored schedule.
class ScheduleTrigger(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    kind: TriggerKind
    timezone: str = Field(min_length=1)
    run_at: AwareDatetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        try:
            _ = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"invalid IANA timezone: {self.timezone!r}") from exc
        if self.kind == "at":
            if (
                self.run_at is None
                or self.cron_expr is not None
                or self.interval_seconds is not None
            ):
                raise ValueError("an at trigger takes run_at only")
            return self
        if self.run_at is not None:
            raise ValueError("a recurring trigger cannot take run_at")
        if self.kind == "every" and (
            self.cron_expr is not None
            or self.interval_seconds is None
            or self.interval_seconds < MIN_INTERVAL_SECONDS
        ):
            raise ValueError(f"an every trigger takes interval_seconds >= {MIN_INTERVAL_SECONDS}")
        if self.kind == "cron" and (not self.cron_expr or self.interval_seconds is not None):
            raise ValueError("a cron trigger takes cron_expr only")
        return self


# meiva:note
# The instant a recurring schedule's next slot is computed after, once slot `nominal` fired at
# `now`: after both, so a schedule that was down for several slots fired once for the latest
# missed one and never replays the others.
def catch_up_base(*, nominal: datetime, now: datetime) -> datetime:
    return max(nominal, now).astimezone(UTC)


class FireDecision(StrEnum):
    NOT_DUE = "not_due"
    FIRE = "fire"
    WAIT = "wait"
    SKIP_OVERRUN = "skip_overrun"


# meiva:note
# What to do with a schedule at `now`. Not yet due, or held by a retry after a refused delivery:
# wait. Due while its previous script run is still running: skip the slot and advance (fires
# never overlap). Otherwise fire.
def decide_fire(
    *,
    next_fire_at: datetime | None,
    retry_at: datetime | None,
    running: bool,
    now: datetime,
) -> FireDecision:
    if next_fire_at is None or next_fire_at > now:
        return FireDecision.NOT_DUE
    if retry_at is not None and retry_at > now:
        return FireDecision.WAIT
    if running:
        return FireDecision.SKIP_OVERRUN
    return FireDecision.FIRE


# meiva:note
# When a schedule whose fire was refused (frozen agent, not the current host, inactive target)
# is tried again: exponential from 30 s, capped at 30 min, so a blocked head never spins.
def retry_after(*, attempt: int, now: datetime) -> datetime:
    if attempt < 1:
        raise ValueError("a retry follows at least one refused attempt")
    delay = min(_RETRY_BASE * (1 << min(attempt - 1, 16)), _RETRY_CAP)
    return now + delay


class RunState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class RunOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    MISSING = "missing"
    INVALID = "invalid"


# meiva:note
# One look at a running script run. `group_alive` is None when liveness cannot be proven either
# way; `outcome` is what the runner wrote; `member_started` says the payload itself was launched.
@dataclass(frozen=True, slots=True)
class RunObservation:
    group_alive: bool | None
    past_deadline: bool
    host_restarted: bool
    outcome: RunOutcome
    member_started: bool


@dataclass(frozen=True, slots=True)
class RunVerdict:
    kill: bool
    state: RunState
    error: str | None = None


# meiva:note
# How a script run ends. A live group keeps running unless it is past its deadline or survived a
# host restart, which kill it (a run never outlives the host that started it). An empty group
# always settles: success needs an ok outcome from a launched payload, a timed-out outcome or a
# kill is a failure or an interruption, and no outcome is a failure. Unprovable liveness waits.
def settle_run(observation: RunObservation) -> RunVerdict | None:
    if observation.group_alive is None:
        return None
    if observation.group_alive:
        if observation.host_restarted:
            return RunVerdict(kill=True, state=RunState.INTERRUPTED, error="host restarted")
        if observation.past_deadline:
            return RunVerdict(kill=True, state=RunState.FAILED, error="timed out")
        return None
    if observation.host_restarted and observation.outcome is RunOutcome.MISSING:
        return RunVerdict(kill=False, state=RunState.INTERRUPTED, error="host restarted")
    match observation.outcome:
        case RunOutcome.SUCCEEDED if observation.member_started:
            return RunVerdict(kill=False, state=RunState.SUCCEEDED)
        case RunOutcome.SUCCEEDED:
            return RunVerdict(kill=False, state=RunState.FAILED, error="payload never started")
        case RunOutcome.TIMED_OUT:
            return RunVerdict(kill=False, state=RunState.FAILED, error="timed out")
        case RunOutcome.MISSING:
            return RunVerdict(kill=False, state=RunState.FAILED, error="no outcome")
        case _:
            return RunVerdict(kill=False, state=RunState.FAILED, error=observation.outcome.value)
