from __future__ import annotations

from datetime import UTC, datetime

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.system_zone import system_clock


def _clock(authoritative: str) -> Clock:
    return Clock(ClockConfig("Asia/Shanghai", authoritative), timers=SYSTEM_TIMERS)


def test_an_unparseable_authoritative_name_degrades_to_the_host_zone_signal() -> None:
    assert _clock(authoritative="Not/AZone").zone() is None


def test_the_system_clock_follows_tz_and_is_authoritative_for_it() -> None:
    moment = datetime(2026, 5, 6, 6, 32, 5, tzinfo=UTC)
    clock = system_clock({"TZ": "Asia/Shanghai"})
    assert clock.timezone == "Asia/Shanghai"
    assert clock.authoritative_timezone == "Asia/Shanghai"
    assert clock.format_timestamp(moment) == "[2026-05-06 Wed 14:32:05]"
