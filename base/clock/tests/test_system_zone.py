import zoneinfo
from datetime import UTC, timedelta, timezone
from pathlib import Path

from base.clock.system_zone import system_timezone, zone_name

_OFFSET = timezone(timedelta(hours=8))


def test_tz_names_the_system_zone() -> None:
    assert system_timezone({"TZ": "Asia/Tokyo"}, local_zone=UTC) == "Asia/Tokyo"


def test_a_tz_that_names_no_zone_falls_back_to_the_local_offset() -> None:
    assert system_timezone({"TZ": "Not/AZone"}, local_zone=_OFFSET) is _OFFSET


def test_the_localtime_link_names_the_zone_without_tz(tmp_path: Path) -> None:
    zone_target = tmp_path / "usr" / "share" / "zoneinfo" / "America" / "Los_Angeles"
    zone_target.parent.mkdir(parents=True)
    _ = zone_target.write_text("")
    localtime_link = tmp_path / "localtime"
    localtime_link.symlink_to(zone_target)

    zone = system_timezone({}, local_zone=UTC, localtime_path=str(localtime_link))

    assert zone == "America/Los_Angeles"


def test_without_tz_or_a_link_the_local_offset_is_the_zone(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing")
    assert system_timezone({}, local_zone=_OFFSET, localtime_path=missing) is _OFFSET


def test_a_zone_without_an_iana_name_keeps_utc() -> None:
    assert zone_name("Asia/Shanghai") == "Asia/Shanghai"
    assert zone_name(_OFFSET) == "UTC"


def test_zones_are_known_on_a_system_without_zone_data() -> None:
    zoneinfo.reset_tzpath(())
    try:
        assert zoneinfo.ZoneInfo.no_cache("UTC").key == "UTC"
    finally:
        zoneinfo.reset_tzpath()
