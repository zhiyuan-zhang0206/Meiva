"""Decode the subscription windows reported by Claude Code's CLI and SDK."""

import json
import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.api_contracts.harness.arp.events import RateLimitObserved
from base.api_contracts.host.transport.status import SubscriptionWindow
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_CLAUDE_WINDOWS: dict[str, tuple[Literal["session", "weekly"], int]] = {
    "five_hour": ("session", 300),
    "seven_day": ("weekly", 10080),
}
_USAGE_SLOTS = {"Current session": "five_hour", "Current week (all models)": "seven_day"}
_USAGE_LINE = re.compile(
    r"^(Current session|Current week \(all models\)):\s+([0-9]+(?:\.[0-9]+)?)% used(?=\s|·|$)"
)
_RESET_SUFFIX = re.compile(r"\bresets\s+(.+)$")
_RESET_TIME = re.compile(
    r"(?:(?P<month>[A-Za-z]{3}) (?P<day>[0-9]{1,2})"
    r"(?:, (?P<year>[0-9]{4}))?(?: at |, ))?"
    r"(?P<hour>[0-9]{1,2})(?::(?P<minute>[0-9]{2}))?(?P<meridiem>am|pm) "
    r"\((?P<zone>[^()\s]+)\)",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def claude_observed_window(event: RateLimitObserved, now: datetime) -> SubscriptionWindow | None:
    slot = _CLAUDE_WINDOWS.get(event.rate_limit_type or "")
    utilization = event.utilization
    if slot is None or utilization is None or not 0 <= utilization <= 1:
        return None
    reset = None if event.resets_at is None else datetime.fromtimestamp(event.resets_at, tz=UTC)
    if reset is not None and reset <= now:
        return None
    name, minutes = slot
    return SubscriptionWindow(
        name=name,
        duration_minutes=minutes,
        remaining_percent=(1 - utilization) * 100,
        resets_at=reset,
    )


def parse_claude_usage_json(raw: str, *, now: datetime) -> tuple[SubscriptionWindow, ...]:
    """Read the all-model quota from a successful zero-turn Claude CLI `/usage` response."""
    result = _usage_result(raw)
    if result is None:
        return ()
    quota, _, _ = result.partition("What's contributing to your usage?")
    windows: dict[str, SubscriptionWindow] = {}
    for line in quota.splitlines():
        window = _usage_window(line.strip(), now)
        if window is None:
            continue
        if window.name in windows:
            return ()
        windows[window.name] = window
    return tuple(windows.values())


def _usage_result(raw: str) -> str | None:
    try:
        payload = object_of(json.loads, raw)
    except (ValueError, RecursionError):
        return None
    events = payload if is_object_list(payload) else [payload]
    result: str | None = None
    for event in events:
        if (
            not is_object_dict(event)
            or event.get("type") == "error"
            or event.get("is_error") is True
        ):
            return None
        if event.get("type") != "result":
            continue
        turns, text = event.get("num_turns"), event.get("result")
        if (
            result is not None
            or event.get("subtype") != "success"
            or event.get("is_error") is not False
            or type(turns) is not int
            or turns != 0
            or not isinstance(text, str)
        ):
            return None
        result = text
    return result


def _usage_window(line: str, now: datetime) -> SubscriptionWindow | None:
    match = _USAGE_LINE.match(line)
    if match is None:
        return None
    label, percent = match.groups()
    used = float(percent)
    if not 0 <= used <= 100:
        return None
    name, minutes = _CLAUDE_WINDOWS[_USAGE_SLOTS[label]]
    reset = _RESET_SUFFIX.search(line, match.end())
    return SubscriptionWindow(
        name=name,
        duration_minutes=minutes,
        remaining_percent=100.0 - used,
        resets_at=None if reset is None else _parse_reset(reset[1], now),
    )


def _parse_reset(raw: str, now: datetime) -> datetime | None:
    match = _RESET_TIME.fullmatch(raw)
    if match is None:
        return None
    hour = int(match["hour"])
    if not 1 <= hour <= 12:
        return None
    try:
        zone = ZoneInfo(match["zone"])
        wall_time = time(
            hour % 12 + 12 * (match["meridiem"].lower() == "pm"), int(match["minute"] or 0)
        )
        local_today = now.astimezone(zone).date()
        if match["month"] is None:
            reset_day = local_today
        else:
            month = _MONTHS.index(match["month"].lower()) + 1
            reset_day = date(int(match["year"] or local_today.year), month, int(match["day"]))
        reset = _utc_reset(reset_day, wall_time, zone, now)
        if reset is None or reset > now or match["year"] is not None:
            return reset
        next_day = (
            reset_day + timedelta(days=1)
            if match["month"] is None
            else reset_day.replace(year=reset_day.year + 1)
        )
        return _utc_reset(next_day, wall_time, zone, now)
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None


def _utc_reset(day: date, wall_time: time, zone: ZoneInfo, now: datetime) -> datetime | None:
    local = datetime.combine(day, wall_time, tzinfo=zone)
    first = local.astimezone(UTC)
    if first.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
        return None
    # During the repeated DST hour the reset can be the second occurrence of this wall time.
    second = local.replace(fold=1).astimezone(UTC)
    return second if first <= now < second else first
