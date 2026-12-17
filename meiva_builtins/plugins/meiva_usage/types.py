# meiva:note
# Rate window types, the probe error class, and timestamp parsing for meiva_usage.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime


class UsageProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class RateWindow:
    used_percent: float
    resets_at: datetime | None = None
    window_minutes: int | None = None


@dataclass(frozen=True)
class WindowPair:
    session: RateWindow | None = None
    weekly: RateWindow | None = None


def parse_timestamp(raw: object) -> datetime:
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e11:
            return datetime.fromtimestamp(val / 1000.0, tz=UTC)
        return datetime.fromtimestamp(val, tz=UTC)
    if isinstance(raw, str):
        cleaned = raw.strip()
        try:
            val = float(cleaned)
        except ValueError:
            val = None
        if val is not None:
            if val > 1e11:
                return datetime.fromtimestamp(val / 1000.0, tz=UTC)
            return datetime.fromtimestamp(val, tz=UTC)
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    raise UsageProbeError(f"Unsupported timestamp value: {raw!r}")


def parse_timestamp_opt(raw: object) -> datetime | None:
    if raw is None:
        return None
    try:
        return parse_timestamp(raw)
    except (UsageProbeError, ValueError, TypeError, OverflowError):
        return None
