from __future__ import annotations

from datetime import UTC, datetime

from base.lm.harness.codex.transcript.errors import MissingFieldError, UnknownValueError


def iso_at(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds")
    except (ValueError, OverflowError, OSError):
        raise UnknownValueError(f"time={ms}") from None


def parse_iso_ms(stamp: str, field: str) -> int:
    try:
        return round(datetime.fromisoformat(stamp).timestamp() * 1000)
    except ValueError:
        raise MissingFieldError(field) from None
