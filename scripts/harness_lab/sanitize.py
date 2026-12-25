"""Deterministic sanitizer and leak detector for CLI stream/transcript recordings.

All UUIDs, provider message/tool IDs, timestamps, signatures, API keys, paths, usernames, and
hostnames are remapped deterministically while preserving cross-references between `stream.jsonl`
and `record.jsonl`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TypeGuard

_UUID_RE = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9a-fA-F])"
)
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b")
_PROVIDER_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])(msg|toolu|call|resp|rs|fc|ctc|ctco)_[A-Za-z0-9_-]{4,}\b"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")
_SK_KEY_RE = re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{6,}")
_GOOGLE_KEY_RE = re.compile(r"\b(?:AIza|ya29\.)[A-Za-z0-9_\-\.]{8,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_BASE_TIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

_REDACTED_FIELDS: Mapping[str, str] = {
    "signature": "<signature>",
    "encrypted_content": "<encrypted>",
}
_EPOCH_SEC_FIELDS = frozenset({"started_at", "completed_at", "startedAt", "completedAt"})
_EPOCH_MS_FIELDS = frozenset(
    {"started_at_ms", "completed_at_ms", "startedAtMs", "completedAtMs", "sentAtMs", "startTime"}
)


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


@dataclass(slots=True)
class Sanitizer:
    """Remaps dynamic and machine-specific values deterministically across related files."""

    replacements: tuple[tuple[str, str], ...] = ()
    base_time: datetime = _BASE_TIME
    _uuids: dict[str, str] = field(default_factory=dict)
    _provider_ids: dict[str, str] = field(default_factory=dict)
    _timestamps: dict[str, int] = field(default_factory=dict)
    _sorted_replacements: tuple[tuple[str, str], ...] = field(init=False, default=())

    def __post_init__(self) -> None:
        cleaned = [(src, dst) for src, dst in self.replacements if src]
        # Replace longer literals (e.g. full workspace path) before shorter prefixes (e.g. HOME).
        cleaned.sort(key=lambda pair: (-len(pair[0]), pair[0]))
        self._sorted_replacements = tuple(cleaned)

    def _map_uuid(self, match: re.Match[str]) -> str:
        raw = match.group(0).lower()
        existing = self._uuids.get(raw)
        if existing is not None:
            return existing
        index = len(self._uuids) + 1
        mapped = f"10000001-0000-4000-8000-{index:012x}"
        self._uuids[raw] = mapped
        return mapped

    def _map_provider_id(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        prefix = match.group(1)
        existing = self._provider_ids.get(raw)
        if existing is not None:
            return existing
        index = len(self._provider_ids) + 1
        mapped = f"{prefix}_lab_{index:02d}"
        self._provider_ids[raw] = mapped
        return mapped

    def _map_iso_timestamp(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        offset = self._timestamps.get(raw)
        if offset is None:
            offset = len(self._timestamps)
            self._timestamps[raw] = offset
        stamp = self.base_time + timedelta(seconds=offset)
        if "." in raw:
            return stamp.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _map_epoch(self, value: int, *, millis: bool) -> int:
        key = f"ms:{value}" if millis else f"s:{value}"
        offset = self._timestamps.get(key)
        if offset is None:
            offset = len(self._timestamps)
            self._timestamps[key] = offset
        base_sec = int(self.base_time.timestamp())
        return (base_sec + offset) * 1000 if millis else base_sec + offset

    def sanitize_text(self, text: str) -> str:
        """Sanitize a single string deterministically."""
        result = text
        for src, dst in self._sorted_replacements:
            result = result.replace(src, dst)
        result = _BEARER_RE.sub("Bearer <REDACTED_KEY>", result)
        result = _SK_KEY_RE.sub("<REDACTED_KEY>", result)
        result = _GOOGLE_KEY_RE.sub("<REDACTED_KEY>", result)
        result = _EMAIL_RE.sub("<EMAIL>", result)
        result = _UUID_RE.sub(self._map_uuid, result)
        result = _PROVIDER_ID_RE.sub(self._map_provider_id, result)
        return _ISO_TS_RE.sub(self._map_iso_timestamp, result)

    def _sanitize_int(self, value: int, key: str | None) -> int:
        if key in _EPOCH_SEC_FIELDS and value > 1_000_000_000:
            return self._map_epoch(value, millis=False)
        if key in _EPOCH_MS_FIELDS and value > 1_000_000_000_000:
            return self._map_epoch(value, millis=True)
        return value

    def sanitize_value(self, value: object, *, key: str | None = None) -> object:
        """Recursively sanitize a JSON-compatible Python value."""
        if key is not None and key in _REDACTED_FIELDS and isinstance(value, str):
            return _REDACTED_FIELDS[key]
        if _is_raw_dict(value):
            return {
                self.sanitize_text(str(raw_k)): self.sanitize_value(raw_v, key=str(raw_k))
                for raw_k, raw_v in value.items()
            }
        if _is_raw_list(value):
            return [self.sanitize_value(item) for item in value]
        if isinstance(value, str):
            return self.sanitize_text(value)
        if isinstance(value, int) and not isinstance(value, bool):
            return self._sanitize_int(value, key)
        return value

    def sanitize_jsonl(self, text: str) -> str:
        """Sanitize every non-empty JSONL line, preserving JSON formatting."""
        out_lines: list[str] = []
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            parsed = _object_of(json.loads, stripped)
            cleaned = self.sanitize_value(parsed)
            out_lines.append(json.dumps(cleaned, ensure_ascii=False))
        return "\n".join(out_lines) + ("\n" if out_lines else "")


def find_leaks(text: str, forbidden: Iterable[str]) -> list[str]:
    """Return every forbidden literal that still appears in `text` (case-insensitive)."""
    haystack = text.lower()
    found: set[str] = set()
    for term in forbidden:
        cleaned = term.strip()
        if not cleaned:
            continue
        if cleaned.lower() in haystack:
            found.add(cleaned)
    return sorted(found)
