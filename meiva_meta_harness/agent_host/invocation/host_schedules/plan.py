# meiva:note
# The decisions of `HostScheduleEngine`: the shape of a trigger, the instant its next slot is
# computed after (`triggers.py` does the calendar arithmetic), whether a due schedule fires or
# skips a slot, and how a script run that was observed ends. Values in, decisions out;
# the engine shell reads the databases and processes and executes what these functions return.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "MIN_INTERVAL_SECONDS",
    "FireDecision",
    "RunObservation",
    "RunState",
    "RunVerdict",
    "ScheduleTrigger",
    "catch_up_base",
    "decide_fire",
    "settle_run",
]

MIN_INTERVAL_SECONDS: Final[int] = 30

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
    SKIP_OVERRUN = "skip_overrun"


# meiva:note
# What to do with a schedule at `now`. Not yet due: nothing. Due while its previous script run is
# still running: skip the slot and advance (fires never overlap). Otherwise fire. A fire that is
# refused (frozen agent, inactive target) is not retried: the slot is skipped and the refusal is
# the schedule's `last_error`.
def decide_fire(*, next_fire_at: datetime | None, running: bool, now: datetime) -> FireDecision:
    if next_fire_at is None or next_fire_at > now:
        return FireDecision.NOT_DUE
    if running:
        return FireDecision.SKIP_OVERRUN
    return FireDecision.FIRE


class RunState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


# meiva:note
# One look at a running script run: whether its process group (recorded by pgid) is alive, and
# the runner's exit status once the host reaped it. The host is the runner's parent, so a run
# that ended under the same host always has a status; one found after a restart has none.
@dataclass(frozen=True, slots=True)
class RunObservation:
    group_alive: bool
    past_deadline: bool
    host_restarted: bool
    returncode: int | None


@dataclass(frozen=True, slots=True)
class RunVerdict:
    kill: bool
    state: RunState
    error: str | None = None


# meiva:note
# How a script run ends. A run never outlives the host that started it: after a restart it is
# killed if still alive and is `interrupted`. Under the same host a live run keeps running until
# its deadline, which kills it; an ended run succeeded on exit status 0 and failed otherwise.
def settle_run(observation: RunObservation) -> RunVerdict | None:
    if observation.host_restarted:
        return RunVerdict(
            kill=observation.group_alive, state=RunState.INTERRUPTED, error="host restarted"
        )
    if observation.group_alive:
        if observation.past_deadline:
            return RunVerdict(kill=True, state=RunState.FAILED, error="timed out")
        return None
    if observation.returncode == 0:
        return RunVerdict(kill=False, state=RunState.SUCCEEDED)
    return RunVerdict(
        kill=False, state=RunState.FAILED, error=f"exit status {observation.returncode}"
    )
