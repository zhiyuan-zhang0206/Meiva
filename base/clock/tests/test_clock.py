from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.system_zone import system_clock


def _clock(
    timezone: str = "Asia/Shanghai",
    authoritative: str | None = "Asia/Shanghai",
    weekday: bool = False,
) -> Clock:
    return Clock(ClockConfig(timezone, authoritative, weekday), timers=SYSTEM_TIMERS)


def test_the_zone_is_the_authoritative_name_and_none_without_one() -> None:
    assert _clock().zone() == ZoneInfo("Asia/Shanghai")
    assert _clock(authoritative=None).zone() is None


def test_an_unparseable_authoritative_name_degrades_to_the_host_zone_signal() -> None:
    assert _clock(authoritative="Not/AZone").zone() is None


def test_the_explicit_zone_follows_the_field_even_when_it_is_the_default() -> None:
    assert _clock(authoritative=None).explicit_zone() == ZoneInfo("Asia/Shanghai")


def test_format_converts_to_the_cluster_zone_with_and_without_the_weekday() -> None:
    moment = datetime(2026, 5, 6, 6, 32, 5, tzinfo=UTC)
    assert _clock().format_timestamp(moment) == "[2026-05-06 14:32:05]"
    assert _clock(weekday=True).format_timestamp(moment) == "[2026-05-06 Wed 14:32:05]"


def test_now_is_the_injected_source() -> None:
    moment = datetime(2026, 5, 6, 6, 32, 5, tzinfo=UTC)
    clock = Clock(
        ClockConfig("Asia/Shanghai", None, False), now=lambda: moment, timers=SYSTEM_TIMERS
    )
    assert clock.now() == moment
    assert clock.now_timestamp() == "[2026-05-06 14:32:05]"


def test_the_system_clock_follows_tz_and_is_authoritative_for_it() -> None:
    moment = datetime(2026, 5, 6, 6, 32, 5, tzinfo=UTC)
    clock = system_clock({"TZ": "Asia/Shanghai"})
    assert clock.timezone == "Asia/Shanghai"
    assert clock.authoritative_timezone == "Asia/Shanghai"
    assert clock.format_timestamp(moment) == "[2026-05-06 14:32:05]"
