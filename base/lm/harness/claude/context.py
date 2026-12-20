from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from base.api_contracts.harness.arp.events import ContextUsage
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.claude.fields import int_or_none
from base.lm.harness.claude.mapping import SYNTHETIC_MODEL, parse_assistant_error
from base.lm.harness.claude.usage import usage_from

# meiva:note
# What a Claude CLI stream-json frame reports about context occupancy:
# `assistant` frames carry the prompt's usage (the same whole-prompt fold as
# `usage.usage_from`), and `result` frames name each model's context window
# under `modelUsage`.
# meiva:link base/lm/harness/claude/docs/claude.md


def context_usage_from(
    message: Mapping[str, object],
    *,
    turn_id: str | None = None,
    window_tokens: int | None = None,
) -> ContextUsage | None:
    if message.get("type") != "assistant":
        return None
    if parse_assistant_error(message) is not None:
        return None
    body = _message_body(message)
    if body.get("model") == SYNTHETIC_MODEL:
        return None
    raw = body.get("usage")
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


def context_window_from(message: Mapping[str, object], *, model: str | None = None) -> int | None:
    if message.get("type") != "result" or model is None:
        return None
    raw = message.get("modelUsage")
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
        self, message: Mapping[str, object], *, turn_id: str | None, generation: int
    ) -> ContextUsage | None:
        event = context_usage_from(message, turn_id=turn_id, window_tokens=self.window_tokens)
        return None if event is None else replace(event, generation=generation)

    def note_result(
        self,
        message: Mapping[str, object],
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


def _message_body(message: Mapping[str, object]) -> dict[str, object]:
    body = message.get("message")
    return body if is_object_dict(body) else {}
