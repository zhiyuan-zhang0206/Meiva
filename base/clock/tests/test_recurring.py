"""Cron slots on the wall clock of a zone whose clocks change."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from base.clock.recurring import cron_fire_after, next_fire


def _fires(expr: str, zone: str, day: date) -> list[str]:
    """The slots of `expr` on the local calendar day `day`, as wall time and offset."""
    tz = ZoneInfo(zone)
    fire = datetime.combine(day, time(), tz) - timedelta(seconds=1)
    found: list[str] = []
    while (fire := next_fire(expr, fire, zone)).astimezone(tz).date() == day:
        found.append(fire.astimezone(tz).strftime("%H:%M%z"))
    return found


@pytest.mark.parametrize(
    ("expr", "zone", "day", "fires"),
    [
        ("15 1 * * *", "America/New_York", date(2026, 11, 1), ["01:15-0400"]),
        ("15 1 * * *", "Europe/London", date(2026, 10, 25), ["01:15+0100"]),
        ("*/30 2 * * *", "Europe/Berlin", date(2026, 10, 25), ["02:00+0200", "02:30+0200"]),
        # Lord Howe Island's clocks go back by half an hour, from 02:00 to 01:30.
        ("*/30 1 * * *", "Australia/Lord_Howe", date(2026, 4, 5), ["01:00+1100", "01:30+1100"]),
    ],
)
def test_a_named_hour_that_comes_twice_fires_the_first_time_only(
    expr: str, zone: str, day: date, fires: list[str]
) -> None:
    assert _fires(expr, zone, day) == fires


def test_a_day_whose_named_hour_came_already_waits_for_the_next() -> None:
    zone = ZoneInfo("America/New_York")
    second_pass = datetime(2026, 11, 1, 1, 10, fold=1, tzinfo=zone)
    fire = next_fire("15 1 * * *", second_pass, zone.key)
    assert fire == datetime(2026, 11, 2, 1, 15, tzinfo=zone)


@pytest.mark.parametrize("expr", ["0 * * * *", "0 0-23 * * *"])
def test_an_hourly_expression_goes_on_through_the_repeated_hour(expr: str) -> None:
    fires = _fires(expr, "America/New_York", date(2026, 11, 1))
    assert len(fires) == 25
    assert fires[:4] == ["00:00-0400", "01:00-0400", "01:00-0500", "02:00-0500"]


@pytest.mark.parametrize("expr", ["0 0 30 2 *", "not a cron"])
def test_a_cron_of_another_program_that_never_fires_has_no_next_fire(expr: str) -> None:
    assert cron_fire_after(expr, datetime(2026, 12, 28, tzinfo=UTC).timestamp(), UTC) is None
