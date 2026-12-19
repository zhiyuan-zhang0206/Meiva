from __future__ import annotations

from dataclasses import replace

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.events import ContextUsage

_SYNTHETIC_MODEL = "<synthetic>"

# meiva:note
# What a Claude SDK message reports about context occupancy: assistant messages carry the
# prompt's usage (uncached input plus cache read and creation, the same whole-prompt fold as
# `mapping._usage`), and result messages name each model's context window under `model_usage`.
# meiva:link base/lm/harness/claude/docs/claude.md


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _int_or_zero(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def context_usage_from(
    message: object,
    *,
    turn_id: str | None = None,
    window_tokens: int | None = None,
) -> ContextUsage | None:
    if type(message).__name__ != "AssistantMessage":
        return None
    if getattr(message, "isApiErrorMessage", None) is True or (
        getattr(message, "is_api_error_message", None) is True
    ):
        return None
    raw_error = _text(getattr(message, "error", None))
    if raw_error is not None and raw_error.strip():
        return None
    if _text(getattr(message, "model", None)) == _SYNTHETIC_MODEL:
        return None
    raw = getattr(message, "usage", None)
    if not is_object_dict(raw):
        return None
    if not any(
        name in raw
        for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ):
        return None
    cache_read = _int_or_zero(raw.get("cache_read_input_tokens"))
    cache_creation = _int_or_zero(raw.get("cache_creation_input_tokens"))
    return ContextUsage(
        used_tokens=_int_or_zero(raw.get("input_tokens")) + cache_read + cache_creation,
        window_tokens=window_tokens,
        turn_id=turn_id,
    )


def context_window_from(message: object, *, model: str | None = None) -> int | None:
    if type(message).__name__ != "ResultMessage":
        return None
    raw = getattr(message, "model_usage", None)
    if not is_object_dict(raw):
        return None
    windows: list[int] = []
    for name, entry in raw.items():
        if not is_object_dict(entry):
            continue
        window = _int_or_none(entry.get("contextWindow"))
        if window is None or window <= 0:
            continue
        if model is not None and name == model:
            return window
        windows.append(window)
    return max(windows) if windows else None


class ContextMeter:
    def __init__(self) -> None:
        self.window_tokens: int | None = None

    def usage_event(
        self, message: object, *, turn_id: str | None, generation: int
    ) -> ContextUsage | None:
        event = context_usage_from(message, turn_id=turn_id, window_tokens=self.window_tokens)
        return None if event is None else replace(event, generation=generation)

    def note_result(
        self,
        message: object,
        *,
        model: str | None,
        last: ContextUsage | None,
        turn_id: str,
        generation: int,
    ) -> ContextUsage | None:
        window = context_window_from(message, model=model)
        if window is None or window == self.window_tokens:
            return None
        self.window_tokens = window
        if last is None:
            return None
        return replace(
            last,
            window_tokens=window,
            turn_id=last.turn_id or turn_id,
            generation=generation,
        )
