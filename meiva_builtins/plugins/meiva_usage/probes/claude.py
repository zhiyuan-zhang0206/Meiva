"""Read subscription quota windows displayed by the official Claude Code CLI.

A setup-token panel can omit the close hint. In that layout the weekly reset
marks the complete reading.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from meiva_builtins.plugins.meiva_usage.formatters import format_dual_window_card
from meiva_builtins.plugins.meiva_usage.probes.terminal import capture_usage_panel
from meiva_builtins.plugins.meiva_usage.types import CardReading, RateWindow, WindowPair

_WINDOW = re.compile(r"^[ \t]*(Current session|Current week \(all models\))[ \t]*$", re.MULTILINE)
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)% used")
_RESET = re.compile(
    r"Resets (?:(\w{3} \d{1,2})(?:,| at) )?(\d{1,2}(?::\d{2})?\s*[ap]m) \(([^)]+)\)", re.I
)


def _reset_at(block: str, now: datetime) -> datetime | None:
    reset = _RESET.search(block)
    if reset is None:
        return None
    try:
        zone = ZoneInfo(reset[3])
        local = now.astimezone(zone)
        time_text = reset[2].replace(" ", "")
        time_format = "%I:%M%p" if ":" in time_text else "%I%p"
        clock = (
            datetime.strptime(f"2000 {time_text}", f"%Y {time_format}").replace(tzinfo=zone).time()
        )
        if reset[1] is None:
            today = datetime.combine(local.date(), clock, zone)
            return today + timedelta(days=1) if today < local - timedelta(minutes=1) else today
        deadline = datetime.strptime(f"{local.year} {reset[1]}", "%Y %b %d").replace(tzinfo=zone)
        deadline = datetime.combine(deadline.date(), clock, zone)
        if deadline < local - timedelta(days=7):
            deadline = deadline.replace(year=local.year + 1)
        return deadline
    except (ValueError, ZoneInfoNotFoundError):
        return None


def _parse_window(block: str, minutes: int, now: datetime) -> RateWindow | None:
    percent = _PERCENT.search(block)
    if percent is None or not 0 <= float(percent[1]) <= 100:
        return None
    return RateWindow(float(percent[1]), _reset_at(block, now), minutes)


def parse_usage_panel(visible: str, now: datetime) -> WindowPair | None:
    if not re.search(r"Settings\s+Status\s+Config\s+Usage\s+Stats", visible):
        return None
    if "Refreshing usage" in visible:
        return None
    parts = _WINDOW.split(visible)
    windows = dict(zip(parts[1::2], parts[2::2], strict=True))
    session = _parse_window(windows.get("Current session", ""), 300, now)
    weekly = _parse_window(
        windows.get("Current week (all models)", "").split("Current week", 1)[0], 10080, now
    )
    has_close_hint = re.search(r"Esc to (?:cancel|close)", visible) is not None
    if not has_close_hint and (
        "Current session" in windows or weekly is None or weekly.resets_at is None
    ):
        return None
    return WindowPair(session=session, weekly=weekly) if session or weekly else None


def probe_claude(
    *,
    user_home: Path,
    environ: Mapping[str, str],
    now: datetime,
    display_tz: tzinfo = UTC,
) -> CardReading:
    windows = capture_usage_panel(
        ("claude", "--no-chrome", "--strict-mcp-config", "--setting-sources", "", "--tools", ""),
        user_home=user_home,
        environ=environ,
        parse=lambda text: parse_usage_panel(text, now),
    )
    return format_dual_window_card(windows.session, windows.weekly, display_tz=display_tz)
