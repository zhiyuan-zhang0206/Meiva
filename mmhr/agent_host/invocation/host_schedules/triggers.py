# meiva:note
# The calendar arithmetic of a `ScheduleTrigger`: a cron expression read in the trigger's own
# zone, or a fixed interval. It sits beside the strict decisions in `plan.py` because cron
# parsing (`croniter`) is outside the strict core.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

from datetime import UTC, datetime

from croniter import CroniterBadDateError

from base.clock.recurring import CronExprError, RecurringTrigger

from .plan import ScheduleTrigger, catch_up_base

__all__ = ["advance", "first_fire", "next_after", "validate_trigger"]


def _recurring(trigger: ScheduleTrigger) -> RecurringTrigger | None:
    if trigger.kind == "at":
        return None
    return RecurringTrigger(
        kind=trigger.kind,
        cron_expr=trigger.cron_expr,
        interval_seconds=trigger.interval_seconds,
        timezone=trigger.timezone,
    )


# meiva:note
# Refuse a trigger whose cron expression does not parse, so a bad schedule is never stored.
def validate_trigger(trigger: ScheduleTrigger) -> None:
    recurring = _recurring(trigger)
    if recurring is None:
        return
    try:
        recurring.validate()
    except CronExprError as exc:
        raise ValueError(str(exc)) from exc


# meiva:note
# The next slot after `instant`, or None when there is none: an `at` trigger has only its own, and a
# cron expression may name its years or a date that never comes.
def next_after(trigger: ScheduleTrigger, instant: datetime) -> datetime | None:
    recurring = _recurring(trigger)
    if recurring is None:
        return None
    try:
        return recurring.next_launch(now=instant, cluster_timezone=trigger.timezone)
    except CroniterBadDateError:
        return None


# meiva:note
# The first fire of a schedule enabled at `now`: an `at` trigger fires at its instant (at once
# when that is past), a recurring one at its next slot after `now`. One without a slot is refused.
def first_fire(trigger: ScheduleTrigger, *, now: datetime) -> datetime:
    if trigger.run_at is not None:
        return trigger.run_at.astimezone(UTC)
    upcoming = next_after(trigger, now)
    if upcoming is None:
        raise ValueError(f"cron expression never fires again: {trigger.cron_expr!r}")
    return upcoming


# meiva:note
# The cursor after slot `nominal` fired at `now`; `None` ends the schedule.
def advance(trigger: ScheduleTrigger, *, nominal: datetime, now: datetime) -> datetime | None:
    return next_after(trigger, catch_up_base(nominal=nominal, now=now))
