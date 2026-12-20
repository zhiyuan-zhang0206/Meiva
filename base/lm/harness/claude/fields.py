from __future__ import annotations

from collections.abc import Mapping

from base.host.boundary.json_values import is_object_dict

# meiva:note
# Small readers of raw Claude CLI stream-json dicts and scalar coercions shared
# by the mapper, inbound classifier, context meter and session, so one wire
# shape has one interpretation.
# meiva:link base/lm/harness/claude/docs/claude.md


def text(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def int_or_zero(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def origin_kind(message: Mapping[str, object]) -> str | None:
    origin = message.get("origin")
    if not is_object_dict(origin):
        return None
    kind = origin.get("kind")
    return kind if isinstance(kind, str) else None


def task_id(message: Mapping[str, object]) -> str:
    raw = message.get("task_id")
    return "" if raw is None else str(raw)
