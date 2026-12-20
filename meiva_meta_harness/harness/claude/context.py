from __future__ import annotations

from dataclasses import replace

from base.api_contracts.harness.arp.events import ContextUsage
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.harness.claude.fields import int_or_none
from meiva_meta_harness.harness.claude.mapping import SYNTHETIC_MODEL, parse_assistant_error
from meiva_meta_harness.harness.claude.usage import usage_from

# meiva:note
# What a Claude SDK message reports about context occupancy: assistant messages carry the
# prompt's usage (the same whole-prompt fold as `mapping.usage_from`), and result messages name
# each model's context window under `model_usage`.
# meiva:link meiva_meta_harness/harness/claude/docs/claude.md


def context_usage_from(
    message: object,
    *,
    turn_id: str | None = None,
    window_tokens: int | None = None,
) -> ContextUsage | None:
    if type(message).__name__ != "AssistantMessage":
        return None
    if parse_assistant_error(message) is not None:
        return None
    if getattr(message, "model", None) == SYNTHETIC_MODEL:
        return None
    raw = getattr(message, "usage", None)
    if not is_object_dict(raw):
        return None
    if not any(
        name in raw
        for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ):
        return None
    return ContextUsage(
        used_tokens=usage_from(raw).input_tokens,
        window_tokens=window_tokens,
        turn_id=turn_id,
    )


def context_window_from(message: object, *, model: str | None = None) -> int | None:
    if type(message).__name__ != "ResultMessage" or model is None:
        return None
    raw = getattr(message, "model_usage", None)
    if not is_object_dict(raw):
        return None
    entry = raw.get(model)
    if not is_object_dict(entry):
        return None
    window = int_or_none(entry.get("contextWindow"))
    return window if window is not None and window > 0 else None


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
