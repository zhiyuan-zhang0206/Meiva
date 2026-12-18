# meiva:note
# The host's system timezone is the one timezone authority. A process resolves it from what the
# operating system says (`TZ`, else the `/etc/localtime` link), never from a Meiva setting; a
# schedule that must run in another zone carries that zone itself and launches with `TZ` set to it.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from datetime import UTC, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig, utc_now

__all__ = ["system_clock", "system_timezone", "zone_name"]


# meiva:note
# The system zone: `TZ` when it names an IANA zone, else the zone the `localtime_path` link points
# into, else `local_zone`, the fixed offset the caller's clock reports for its current instant.
def system_timezone(
    environ: Mapping[str, str],
    *,
    local_zone: tzinfo,
    localtime_path: str = "/etc/localtime",
) -> str | tzinfo:
    raw_tz = environ.get("TZ", "").strip()
    if raw_tz:
        try:
            _ = ZoneInfo(raw_tz)
        except (ZoneInfoNotFoundError, ValueError):
            return local_zone
        return raw_tz
    try:
        target = os.path.realpath(localtime_path)
    except OSError:
        target = ""
    marker = "/zoneinfo/"
    if marker in target:
        candidate = target.split(marker, 1)[1]
        try:
            _ = ZoneInfo(candidate)
            return candidate
        except (ZoneInfoNotFoundError, ValueError):
            logging.getLogger(__name__).debug("Ignoring non-IANA localtime target %r", candidate)
    return local_zone


# meiva:note
# The name a clock can carry for a resolved system zone. A zone without an IANA name (a bare
# offset) has no name another process can rebuild, so the clock keeps UTC and says so in its
# timestamps rather than guessing a region.
def zone_name(zone: str | tzinfo) -> str:
    return zone if isinstance(zone, str) else "UTC"


# meiva:note
# The wall clock of this host: UTC instants, formatted for people in the system timezone (`TZ` in
# `environ` when set, else the operating system's zone). The system timezone is the only timezone
# authority, so the clock is authoritative for it.
def system_clock(environ: Mapping[str, str]) -> Clock:
    local = utc_now().astimezone().tzinfo or UTC
    name = zone_name(system_timezone(environ, local_zone=local))
    return Clock(ClockConfig(name, name, message_timestamp_weekday=False), timers=SYSTEM_TIMERS)
