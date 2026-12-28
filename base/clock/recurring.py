# meiva:note
# Recurring trigger arithmetic lives below both daemon provisioning and plugin surfaces so every
# caller computes the same timezone-aware slot without importing daemon runtime code.
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

RecurringTriggerKind = Literal["cron", "every"]

_HOUR_FIELD: Final = 1


class CronExprError(Exception):
    pass


def validate_timezone(tz: str) -> None:
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, KeyError) as exc:
        raise ValueError(f"invalid IANA timezone: {tz!r}") from exc


def validate_cron(expr: str, *, now: _dt.datetime) -> None:
    try:
        croniter(expr, now)
    except (ValueError, KeyError) as exc:
        raise CronExprError(f"invalid cron expression: {expr!r}") from exc


# meiva:note
# The first slot of `expr` after `after`, on the wall clock of `timezone`. When clocks go back, an
# hour of wall time comes twice. An expression that names its hours, like a daily one, fires only
# the first time; one that matches every hour goes on through both.
def next_fire(
    expr: str,
    after: _dt.datetime,
    timezone: str | None = None,
    tolerance: _dt.timedelta | None = None,
) -> _dt.datetime:
    base = after
    if base.tzinfo is None:
        base = base.replace(tzinfo=_dt.UTC)
    if tolerance is not None:
        base = base - tolerance

    compute_tz = ZoneInfo(timezone) if timezone else _dt.UTC
    base_in_tz = base.astimezone(compute_tz)
    try:
        iterator = croniter(expr, base_in_tz)
    except (ValueError, KeyError) as exc:
        raise CronExprError(f"invalid cron expression: {expr!r}") from exc
    names_hours = iterator.expanded[_HOUR_FIELD] != ["*"]
    while True:
        nxt: _dt.datetime = iterator.get_next(_dt.datetime)
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=compute_tz)
        fire = nxt.astimezone(_dt.UTC)
        # `fold` is 1 only in the second pass of a repeated hour.
        if not (names_hours and fire.astimezone(compute_tz).fold):
            return fire


def cron_fire_after(expr: str, after: float, zone: _dt.tzinfo) -> float | None:
    """The first epoch second after `after` that matches `expr` in `zone`; None for a bad `expr`,
    or one whose date never comes, like February 30.

    For a cron that another program holds: it evaluates it in its own process's zone, which may
    have no IANA name, and its expression is not ours to reject.
    """
    try:
        iterator = croniter(expr, _dt.datetime.fromtimestamp(after, tz=zone))
        return iterator.get_next(_dt.datetime).timestamp()
    except (ValueError, KeyError):
        return None


@dataclass(frozen=True)
class RecurringTrigger:
    kind: RecurringTriggerKind
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str | None = None

    def validate(self) -> None:
        if self.kind not in ("cron", "every"):
            raise ValueError("trigger kind must be 'cron' or 'every'")
        if self.timezone is not None:
            validate_timezone(self.timezone)
        if self.kind == "cron":
            if not self.cron_expr or self.interval_seconds is not None:
                raise ValueError("cron trigger requires cron_expr only")
            validate_cron(self.cron_expr, now=_dt.datetime(2000, 1, 1, tzinfo=_dt.UTC))
            return
        if self.cron_expr is not None or self.interval_seconds is None:
            raise ValueError("every trigger requires interval_seconds only")
        if self.interval_seconds < 30:
            raise ValueError("interval_seconds must be at least 30")

    def next_launch(self, *, now: _dt.datetime, cluster_timezone: str) -> _dt.datetime:
        self.validate()
        normalized = now.astimezone(_dt.UTC)
        if self.kind == "cron":
            if self.cron_expr is None:
                raise AssertionError("validated cron trigger lost cron_expr")
            return next_fire(self.cron_expr, normalized, self.timezone or cluster_timezone)
        if self.interval_seconds is None:
            raise AssertionError("validated every trigger lost interval_seconds")
        return normalized + _dt.timedelta(seconds=self.interval_seconds)
