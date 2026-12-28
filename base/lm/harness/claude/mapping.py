from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    AssistantText,
    ContextCompacted,
    RateLimitObserved,
    ReasoningDelta,
    ReasoningText,
    SessionStarted,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    UnsolicitedOutput,
    Usage,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.fields import (
    float_or_none,
    int_or_none,
    int_or_zero,
    origin_kind,
    text,
)
from base.lm.harness.claude.usage import usage_from
from base.lm.harness.faults import sanitize_error_text

SYNTHETIC_MODEL = "<synthetic>"

# meiva:note
# Dispatch reads the raw CLI stream-json `type` (and `subtype` for `system`
# frames) directly. Unknown frame types and unknown system subtypes map to no
# events so newer CLI builds remain compatible without throwing parse errors.
# meiva:link base/lm/harness/claude/docs/claude.md


@dataclass(frozen=True, slots=True)
class ResultFields:
    session_id: str | None
    subtype: str
    is_error: bool
    stop_reason: str | None
    num_turns: int
    duration_ms: int
    usage: Usage
    # The CLI's running total, not the cost of this turn. A resumed session goes on from its
    # earlier total, and `/clear` starts again from zero.
    total_cost_usd: float | None
    result_text: str | None
    permission_denials: tuple[str, ...]
    # meiva:note
    # A failed API call arrives as `is_error=True` with `subtype="success"`:
    # `api_error_status` carries the HTTP status and `result` carries the
    # provider's message. `subtype` says "success" on that shape, so it cannot
    # name the failure.
    api_error_status: int | None
    errors: tuple[str, ...]
    origin_kind: str | None
    interrupted: bool


@dataclass(frozen=True, slots=True)
class AssistantError:
    error: str | None
    text: str | None
    api_error_status: int | None


# meiva:note
# An `assistant` frame carries one finished block and no index, and a message is several
# frames. `next_index` is the API index of the block the next frame reports: the stream sets
# it when a block opens (a blank text block opens and gets no frame, so counting frames alone
# drifts), and each frame moves it on, which is all there is when the CLI fell back to a
# request that does not stream.
# meiva:link base/lm/harness/docs/streaming-reconciliation.md
class StreamedMessage:
    def __init__(self) -> None:
        self.message_id: str | None = None
        self.next_index = 0
        self.kinds: dict[str, Literal["reasoning", "reply"]] = {}
        self.seen: set[str] = set()

    def block(self, index: object) -> str | None:
        if self.message_id is None or not isinstance(index, int) or isinstance(index, bool):
            return None
        return f"{self.message_id}:{index}"

    def begin(self, message: dict[str, object]) -> None:
        ident = message.get("id")
        self.message_id = ident if isinstance(ident, str) and ident else None
        self.next_index = 0
        self.kinds.clear()
        self.seen.clear()

    def finished_blocks(self, message: dict[str, object], count: int) -> list[str | None]:
        if text(message.get("id")) != self.message_id:
            self.begin(message)
        first = self.next_index
        self.next_index += count
        return [self.block(index) for index in range(first, self.next_index)]

    def open_block(self, index: object, content: dict[str, object]) -> None:
        block = self.block(index)
        if block is None or not isinstance(index, int):
            return
        self.next_index = index
        kind = content.get("type")
        if kind == "thinking":
            self.kinds[block] = "reasoning"
        elif kind == "text":
            self.kinds[block] = "reply"

    def deltas(self, delta: dict[str, object], turn: str, block: str | None) -> list[ArpEvent]:
        events = _delta(delta, turn, block)
        if block is not None and events:
            self.seen.add(block)
        return events


def map_message(
    message: Mapping[str, object],
    *,
    turn_id: str | None,
    streamed: StreamedMessage | None = None,
) -> list[ArpEvent]:
    frame_type = message.get("type")
    is_task_notification = frame_type == "system" and message.get("subtype") == "task_notification"
    if not is_task_notification and is_subagent_message(message):
        return []
    if frame_type == "stream_event":
        return _stream(message, turn_id, streamed or StreamedMessage())
    if frame_type == "assistant":
        return _assistant(message, turn_id, streamed or StreamedMessage())
    if frame_type == "system":
        return _system(message, turn_id)
    if frame_type == "user":
        return _user(message, turn_id)
    if frame_type == "rate_limit_event":
        return _rate_limit(message, turn_id)
    return []


# meiva:note
# Claude CLI emits `<synthetic>` `assistant` frames with `error` (e.g.
# `authentication_failed`) and `isApiErrorMessage=True` when an API/auth request
# fails permanently, while the trailing `result` often carries `errors=[]` and
# `subtype="success"`. Reading raw JSON preserves `isApiErrorMessage` directly;
# either signal marks an error frame here, while non-error `<synthetic>` rows
# such as "No response requested." carry neither and are ignored.
def parse_assistant_error(message: Mapping[str, object]) -> AssistantError | None:
    if message.get("type") != "assistant":
        return None
    raw_error = text(message.get("error"))
    error = sanitize_error_text(raw_error) if raw_error is not None and raw_error.strip() else None
    is_api_error = (
        message.get("isApiErrorMessage") is True or message.get("is_api_error_message") is True
    )
    if not is_api_error and error is None:
        return None
    return AssistantError(
        error=error or None,
        text=_assistant_error_text(message),
        api_error_status=_assistant_api_status(message),
    )


def _assistant_error_text(message: Mapping[str, object]) -> str | None:
    parts: list[str] = []
    for block in _as_list(_message_body(message).get("content")):
        block_text = _block_text(block)
        if block_text:
            parts.append(block_text)
    if not parts:
        return None
    return sanitize_error_text("\n".join(parts)) or None


def _block_text(block: object) -> str | None:
    if not is_object_dict(block) or block.get("type") != "text":
        return None
    value = block.get("text")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _assistant_api_status(message: Mapping[str, object]) -> int | None:
    status = int_or_none(message.get("api_error_status"))
    if status is not None:
        return status
    return int_or_none(message.get("apiErrorStatus"))


def parse_result(message: Mapping[str, object]) -> ResultFields:
    result_text = text(message.get("result"))
    api_error_status = int_or_none(message.get("api_error_status"))
    errors = _messages(message.get("errors"))
    return ResultFields(
        session_id=text(message.get("session_id")),
        subtype=text(message.get("subtype")) or "unknown",
        is_error=bool(message.get("is_error", False)),
        stop_reason=text(message.get("stop_reason")),
        num_turns=int_or_zero(message.get("num_turns")),
        duration_ms=int_or_zero(message.get("duration_ms")),
        usage=usage_from(message.get("usage")),
        total_cost_usd=float_or_none(message.get("total_cost_usd")),
        result_text=result_text,
        permission_denials=_denials(message.get("permission_denials")),
        api_error_status=api_error_status,
        errors=errors or _api_error_sentence(api_error_status, result_text),
        origin_kind=origin_kind(message),
        interrupted=message.get("terminal_reason") in ("aborted_streaming", "aborted_tools"),
    )


def _api_error_sentence(api_error_status: int | None, result_text: str | None) -> tuple[str, ...]:
    if api_error_status is None or not result_text:
        return ()
    sanitized = sanitize_error_text(result_text)
    return (sanitized,) if sanitized else ()


def _system(message: Mapping[str, object], turn_id: str | None) -> list[ArpEvent]:
    subtype = message.get("subtype")
    if subtype == "compact_boundary":
        return [ContextCompacted(turn_id=turn_id)]
    if subtype == "task_notification":
        return _task_notification(message)
    if subtype != "init":
        return []
    return [
        SessionStarted(
            session_id=str(message.get("session_id", "")),
            model=text(message.get("model")),
            cwd=text(message.get("cwd")),
            api_key_source=text(message.get("apiKeySource")),
            turn_id=turn_id,
        )
    ]


def _stream(
    message: Mapping[str, object], turn_id: str | None, streamed: StreamedMessage
) -> list[ArpEvent]:
    event = _as_dict(message.get("event"))
    if event.get("type") == "message_start":
        streamed.begin(_as_dict(event.get("message")))
        return []
    if turn_id is None:
        return []
    block = streamed.block(event.get("index"))
    kind = event.get("type")
    if kind == "content_block_delta":
        return streamed.deltas(_as_dict(event.get("delta")), turn_id, block)
    if kind == "content_block_start":
        streamed.open_block(event.get("index"), _as_dict(event.get("content_block")))
    elif kind == "content_block_stop" and block is not None:
        lane = streamed.kinds.pop(block, None)
        return [] if lane is None else [TextBlockCompleted(turn_id, block, lane)]
    return []


def _delta(delta: dict[str, object], turn_id: str, block: str | None) -> list[ArpEvent]:
    if delta.get("type") == "thinking_delta":
        thinking = delta.get("thinking")
        if isinstance(thinking, str) and thinking:
            return [ReasoningDelta(turn_id=turn_id, text=thinking, block=block)]
    elif delta.get("type") == "text_delta":
        value = delta.get("text")
        if isinstance(value, str) and value:
            return [TextDelta(turn_id=turn_id, text=value, block=block)]
    return []


def _assistant(
    message: Mapping[str, object], turn_id: str | None, streamed: StreamedMessage
) -> list[ArpEvent]:
    if turn_id is None:
        return []
    if parse_assistant_error(message) is not None:
        return []
    body = _message_body(message)
    if text(body.get("model")) == SYNTHETIC_MODEL:
        return []
    events: list[ArpEvent] = []
    blocks = _as_list(body.get("content"))
    for block, block_id in zip(blocks, streamed.finished_blocks(body, len(blocks)), strict=True):
        if not is_object_dict(block):
            continue
        kind = block.get("type")
        if kind == "thinking":
            thinking = text(block.get("thinking"))
            if thinking:
                events.append(ReasoningText(turn_id, thinking, block_id, block_id in streamed.seen))
        elif kind == "text":
            block_text = text(block.get("text"))
            if block_text:
                events.append(
                    AssistantText(
                        turn_id,
                        block_text,
                        block=block_id,
                        already_streamed=block_id in streamed.seen,
                    )
                )
        elif kind == "tool_use":
            events.append(
                ToolUse(
                    turn_id=turn_id,
                    tool_use_id=str(block.get("id", "")),
                    name=str(block.get("name", "")),
                    tool_input=_dict(block.get("input")),
                    block=block_id,
                )
            )
    return events


# meiva:note
# A child content frame names the parent call that launched it. The parent
# session projects only its own conversation, including separately dispatched
# task notifications.
# meiva:link base/lm/harness/claude/docs/claude.md
def is_subagent_message(message: Mapping[str, object]) -> bool:
    value = message.get("parent_tool_use_id")
    return isinstance(value, str) and bool(value)


def _user(message: Mapping[str, object], turn_id: str | None) -> list[ArpEvent]:
    if turn_id is None:
        return []
    events: list[ArpEvent] = []
    for block in _as_list(_message_body(message).get("content")):
        if not is_object_dict(block) or block.get("type") != "tool_result":
            continue
        events.append(
            ToolResult(
                turn_id=turn_id,
                tool_use_id=str(block.get("tool_use_id", "")),
                is_error=bool(block.get("is_error", False)),
                content=_render(block.get("content")),
            )
        )
    return events


def _rate_limit(message: Mapping[str, object], turn_id: str | None) -> list[ArpEvent]:
    info = message.get("rate_limit_info")
    if not is_object_dict(info):
        return []
    resets_at = int_or_none(info.get("resetsAt"))
    if resets_at is None:
        resets_at = int_or_none(info.get("resets_at"))
    rate_limit_type = text(info.get("rateLimitType")) or text(info.get("rate_limit_type"))
    top = RateLimitObserved(
        status=text(info.get("status")) or "unknown",
        utilization=float_or_none(info.get("utilization")),
        resets_at=resets_at,
        rate_limit_type=rate_limit_type,
        turn_id=turn_id,
        session_id=text(message.get("session_id")),
    )
    events = _unified_rate_limit_windows(info, top=top)
    seen_types = {event.rate_limit_type for event in events if isinstance(event, RateLimitObserved)}
    if not events or (top.utilization is not None and top.rate_limit_type not in seen_types):
        events.append(top)
    return events


def _unified_rate_limit_windows(
    info: Mapping[str, object], *, top: RateLimitObserved
) -> list[ArpEvent]:
    unified = info.get("unifiedWindows")
    if not is_object_dict(unified):
        return []
    events: list[ArpEvent] = []
    for window_type, window in unified.items():
        if not is_object_dict(window):
            continue
        utilization = float_or_none(window.get("utilization"))
        resets_at = int_or_none(window.get("resetsAt"))
        if resets_at is None:
            resets_at = int_or_none(window.get("resets_at"))
        if window_type == top.rate_limit_type:
            utilization = top.utilization if utilization is None else utilization
            resets_at = top.resets_at if resets_at is None else resets_at
        events.append(
            RateLimitObserved(
                status=text(window.get("status"))
                or (top.status if window_type == top.rate_limit_type else "unknown"),
                utilization=utilization,
                resets_at=resets_at,
                rate_limit_type=window_type,
                turn_id=top.turn_id,
                session_id=top.session_id,
            )
        )
    return events


def _task_notification(message: Mapping[str, object]) -> list[ArpEvent]:
    task_id = text(message.get("task_id")) or "unknown"
    status = text(message.get("status")) or "unknown"
    lines = [f"Background task {task_id} reported {status}."]
    summary = text(message.get("summary"))
    if summary:
        lines.append(summary)
    output_file = text(message.get("output_file"))
    if output_file:
        lines.append(f"Output file: {output_file}")
    return [
        UnsolicitedOutput(
            source="task-notification",
            text="\n".join(lines),
        )
    ]


# meiva:note
# The status a `task_updated` frame reports, or None when it reports none: the
# adapter stops tracking the task it names only on terminal statuses, so a task
# that never reported terminal is still stopped by `close()` rather than left
# running under a dead session.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
def task_update_status(message: Mapping[str, object]) -> str | None:
    return text(_as_dict(message.get("patch")).get("status"))


def _denials(raw: object) -> tuple[str, ...]:
    names: list[str] = []
    for item in _as_list(raw):
        if is_object_dict(item):
            names.append(str(item.get("tool_name") or item.get("name") or item))
        else:
            names.append(str(item))
    return tuple(names)


def _messages(raw: object) -> tuple[str, ...]:
    return tuple(
        sanitized for item in _as_list(raw) if (sanitized := sanitize_error_text(str(item)))
    )


def _render(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    blocks = _as_list(content)
    if blocks:
        parts: list[str] = []
        for block in blocks:
            if is_object_dict(block):
                block_text = block.get("text")
                parts.append(
                    block_text if isinstance(block_text, str) else str(block.get("type", ""))
                )
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)
    return str(content)


def _dict(value: object) -> dict[str, object]:
    if is_object_dict(value):
        return value
    if value is None:
        return {}
    return {"value": value}


def _as_dict(value: object) -> dict[str, object]:
    return value if is_object_dict(value) else {}


def _as_list(value: object) -> list[object]:
    return value if is_object_list(value) else []


def _message_body(message: Mapping[str, object]) -> dict[str, object]:
    body = message.get("message")
    return body if is_object_dict(body) else {}
