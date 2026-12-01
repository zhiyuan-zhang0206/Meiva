from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

from meiva_builtins.plugins.meiva_usage.default_config import CollectorConfig, antigravity_card_ids
from meiva_builtins.plugins.meiva_usage.formatters import format_antigravity_group_card
from meiva_builtins.plugins.meiva_usage.probes.terminal import capture_usage_panel
from meiva_builtins.plugins.meiva_usage.types import CardReading, RateWindow, WindowPair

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


def _reading(pair: WindowPair | None, name: str, display_tz: tzinfo) -> CardReading:
    if pair is None or (pair.session is None and pair.weekly is None):
        return CardReading(
            value="—", detail=f"{name} quota missing from the CLI panel", status="error"
        )
    return format_antigravity_group_card(pair, display_tz=display_tz)


def probe_antigravity(
    collector: CollectorConfig,
    *,
    user_home: Path,
    environ: Mapping[str, str],
    now: datetime,
    display_tz: tzinfo = UTC,
) -> dict[str, CardReading]:
    groups = capture_usage_panel(
        ("agy", "--mode", "plan"),
        user_home=user_home,
        environ=environ,
        parse=lambda text: parse_usage_panel(text, now),
    )
    gemini_id, claude_gpt_id = antigravity_card_ids(collector.id)
    return {
        gemini_id: _reading(groups.get("GEMINI MODELS"), "Gemini Models", display_tz),
        claude_gpt_id: _reading(
            groups.get("CLAUDE AND GPT MODELS"), "Claude and GPT models", display_tz
        ),
    }
