from __future__ import annotations

import re
from datetime import datetime, timedelta

from meiva_builtins.plugins.meiva_usage.types import RateWindow, WindowPair

_GROUP = re.compile(r"^\s*(GEMINI MODELS|CLAUDE AND GPT MODELS)[ \t]*$", re.MULTILINE)
_WINDOW = re.compile(r"^\s*(Weekly|Five Hour) Limit Remaining[ \t]*$", re.MULTILINE)
_PERCENT = re.compile(r"\][ \t]+(\d+(?:\.\d+)?)%")
_RESET = re.compile(r"Refreshes in ((?:\d+[dhms][ \t]*)+)")
_DURATION_PART = re.compile(r"(\d+)([dhms])")
_DURATION_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _parse_window(block: str, minutes: int, now: datetime) -> RateWindow | None:
    percent = _PERCENT.search(block)
    if percent is None:
        return None
    remaining = float(percent[1])
    if not 0 <= remaining <= 100:
        return None
    reset = _RESET.search(block)
    resets_at = None
    if reset is not None:
        seconds = sum(
            int(part[1]) * _DURATION_UNITS[part[2]] for part in _DURATION_PART.finditer(reset[1])
        )
        resets_at = now + timedelta(seconds=seconds)
    return RateWindow(100 - remaining, resets_at, minutes)


def _parse_group(block: str, now: datetime) -> WindowPair:
    parts = _WINDOW.split(block)
    windows = dict(zip(parts[1::2], parts[2::2], strict=True))
    return WindowPair(
        session=_parse_window(windows.get("Five Hour", ""), 300, now),
        weekly=_parse_window(windows.get("Weekly", ""), 10080, now),
    )


def parse_usage_panel(visible: str, now: datetime) -> dict[str, WindowPair] | None:
    if "Models & Quota" not in visible or "esc Close" not in visible:
        return None
    parts = _GROUP.split(visible)
    groups = {
        name: _parse_group(block, now) for name, block in zip(parts[1::2], parts[2::2], strict=True)
    }
    return groups if any(pair.session or pair.weekly for pair in groups.values()) else None
