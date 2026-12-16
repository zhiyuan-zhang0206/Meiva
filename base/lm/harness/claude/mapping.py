from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.events import (
    AssistantText,
    BridgeEvent,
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
from base.lm.harness.faults import sanitize_error_text

_SYNTHETIC_MODEL = "<synthetic>"

# meiva:note
# Dispatch is by class name rather than `isinstance`: the SDK is injected, and a
# test fake carries the same class names and fields. An unknown message maps to
# nothing, which is how a newer SDK stays compatible.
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
    cost_usd: float | None
    result_text: str | None
    permission_denials: tuple[str, ...]
    # meiva:note
    # A failed API call arrives as `is_error=True` with `subtype="success"`: `api_error_status`
    # carries the HTTP status (the SDK documents 429/500/529 and this 400) and `result` carries the
    # provider's message. `subtype` says "success" on that shape, so it cannot name the failure.
    api_error_status: int | None
    errors: tuple[str, ...]
    # meiva:note
    # The CLI names what started the turn a result reports on: `human` for a prompt
    # this session submitted, `task-notification` for the CLI's own turn over a
    # background task it finished without us, and nothing at all on a CLI too old to
    # name it. `_claim` is what decides which of those can be our turn's boundary.
    # meiva:link base/lm/harness/claude/docs/claude.md
    origin_kind: str | None
    interrupted: bool


@dataclass(frozen=True, slots=True)
class AssistantError:
    error: str | None
    text: str | None
    api_error_status: int | None


class StreamedMessage:
    def __init__(self) -> None:
        self.message_id: str | None = None
        self.kinds: dict[str, Literal["reasoning", "reply"]] = {}
        self.seen: set[Literal["reasoning", "reply"]] = set()

    def block(self, index: object) -> str | None:
        if self.message_id is None or not isinstance(index, int) or isinstance(index, bool):
            return None
        return f"{self.message_id}:{index}"

    def begin(self, message: dict[str, object]) -> None:
        ident = message.get("id")
        self.message_id = ident if isinstance(ident, str) and ident else None
        self.kinds.clear()
        self.seen.clear()

    def note_block(self, block: str, content: dict[str, object]) -> None:
        kind = content.get("type")
        if kind == "thinking":
            self.kinds[block] = "reasoning"
        elif kind == "text":
            self.kinds[block] = "reply"

    def deltas(self, delta: dict[str, object], turn: str, block: str | None) -> list[BridgeEvent]:
        events = _delta(delta, turn, block)
        if block is not None:
            for event in events:
                self.seen.add("reasoning" if isinstance(event, ReasoningDelta) else "reply")
        return events


def map_message(
    message: object, *, turn_id: str | None, streamed: StreamedMessage | None = None
) -> list[BridgeEvent]:
    kind = type(message).__name__
    if kind != "TaskNotificationMessage" and is_subagent_message(message):
        return []
    if kind == "StreamEvent":
        return _stream(message, turn_id, streamed)
    if kind == "AssistantMessage":
        return _assistant(message, turn_id, streamed)
    handler = _HANDLERS.get(kind)
    if handler is None:
        return []
    return handler(message, turn_id)


# meiva:note
# Claude CLI emits `<synthetic>` `AssistantMessage` frames with `error` (e.g. `authentication_failed`)
# and `isApiErrorMessage=True` when an API/auth request fails permanently, while the trailing
# `ResultMessage` often carries `errors=[]` and `subtype="success"`. `claude_agent_sdk` forwards
# `error` (and `model`/`content`) on `AssistantMessage` while dropping `isApiErrorMessage`, so
# either signal marks an error frame here; non-error `<synthetic>` rows such as "No response
# requested." carry neither and are ignored.
def parse_assistant_error(message: object) -> AssistantError | None:
    if type(message).__name__ != "AssistantMessage":
        return None
    raw_error = _text(getattr(message, "error", None))
    error = sanitize_error_text(raw_error) if raw_error is not None and raw_error.strip() else None
    is_api_error = (
        getattr(message, "isApiErrorMessage", None) is True
        or getattr(message, "is_api_error_message", None) is True
    )
    if not is_api_error and error is None:
        return None
    return AssistantError(
        error=error or None,
        text=_assistant_error_text(message),
        api_error_status=_assistant_api_status(message),
    )


def _assistant_error_text(message: object) -> str | None:
    parts: list[str] = []
    for block in _as_list(getattr(message, "content", None)):
        text = _block_text(block)
        if text:
            parts.append(text)
    if not parts:
        return None
    return sanitize_error_text("\n".join(parts)) or None


def _block_text(block: object) -> str | None:
    text: object = None
    if type(block).__name__ == "TextBlock":
        text = getattr(block, "text", None)
    elif is_object_dict(block) and block.get("type") == "text":
        text = block.get("text")
    return text.strip() if isinstance(text, str) and text.strip() else None


def _assistant_api_status(message: object) -> int | None:
    status = _int_or_none(getattr(message, "api_error_status", None))
    if status is not None:
        return status
    return _int_or_none(getattr(message, "apiErrorStatus", None))


def parse_result(message: object) -> ResultFields:
    result_text = _text(getattr(message, "result", None))
    api_error_status = _int_or_none(getattr(message, "api_error_status", None))
    errors = _messages(getattr(message, "errors", None))
    return ResultFields(
        session_id=_text(getattr(message, "session_id", None)),
        subtype=_text(getattr(message, "subtype", None)) or "unknown",
        is_error=bool(getattr(message, "is_error", False)),
        stop_reason=_text(getattr(message, "stop_reason", None)),
        num_turns=int(getattr(message, "num_turns", 0) or 0),
        duration_ms=int(getattr(message, "duration_ms", 0) or 0),
        usage=_usage(getattr(message, "usage", None)),
        cost_usd=_float_or_none(getattr(message, "total_cost_usd", None)),
        result_text=result_text,
        permission_denials=_denials(getattr(message, "permission_denials", None)),
        api_error_status=api_error_status,
        errors=errors or _api_error_sentence(api_error_status, result_text),
        origin_kind=_origin_kind(getattr(message, "origin", None)),
        interrupted=getattr(message, "terminal_reason", None)
        in ("aborted_streaming", "aborted_tools"),
    )


# meiva:note
# On the failed-API-call shape the provider's sentence is the whole statement about what went
# wrong, and the CLI may send it in `result` with no error list beside it. Declared as an error
# here, it reaches the fault message; left only in `result`, the turn's reply text was what got
# quoted instead (#6498). The status is what marks the shape: without one, `result` may just as
# well be the assistant's own reply.
def _api_error_sentence(api_error_status: int | None, result_text: str | None) -> tuple[str, ...]:
    if api_error_status is None or not result_text:
        return ()
    sanitized = sanitize_error_text(result_text)
    return (sanitized,) if sanitized else ()


def _system(message: object, turn_id: str | None) -> list[BridgeEvent]:
    subtype = getattr(message, "subtype", None)
    if subtype == "compact_boundary":
        return [ContextCompacted(turn_id=turn_id)]
    if subtype != "init":
        return []
    data = _as_dict(getattr(message, "data", None))
    return [
        SessionStarted(
            session_id=str(data.get("session_id", "")),
            model=_text(data.get("model")),
            cwd=_text(data.get("cwd")),
            api_key_source=_text(data.get("apiKeySource")),
            turn_id=turn_id,
        )
    ]


def _stream(
    message: object, turn_id: str | None, streamed: StreamedMessage | None
) -> list[BridgeEvent]:
    event = _as_dict(getattr(message, "event", None))
    if event.get("type") == "message_start":
        if streamed is not None:
            streamed.begin(_as_dict(event.get("message")))
        return []
    if turn_id is None:
        return []
    block = None if streamed is None else streamed.block(event.get("index"))
    kind = event.get("type")
    if kind == "content_block_delta":
        delta = _as_dict(event.get("delta"))
        return (
            _delta(delta, turn_id, block)
            if streamed is None
            else streamed.deltas(delta, turn_id, block)
        )
    if streamed is not None and block is not None:
        if kind == "content_block_start":
            streamed.note_block(block, _as_dict(event.get("content_block")))
        elif kind == "content_block_stop" and (lane := streamed.kinds.pop(block, None)) is not None:
            return [TextBlockCompleted(turn_id, block, lane)]
    return []


def _delta(delta: dict[str, object], turn_id: str, block: str | None) -> list[BridgeEvent]:
    if delta.get("type") == "thinking_delta":
        thinking = delta.get("thinking")
        if isinstance(thinking, str) and thinking:
            return [ReasoningDelta(turn_id=turn_id, text=thinking, block=block)]
    elif delta.get("type") == "text_delta":
        text = delta.get("text")
        if isinstance(text, str) and text:
            return [TextDelta(turn_id=turn_id, text=text, block=block)]
    return []


def _assistant_block_id(message_id: str | None, index: int) -> str | None:
    return f"{message_id}:{index}" if message_id else None


def _assistant(
    message: object, turn_id: str | None, streamed: StreamedMessage | None
) -> list[BridgeEvent]:
    if turn_id is None:
        return []
    if parse_assistant_error(message) is not None:
        return []
    if _text(getattr(message, "model", None)) == _SYNTHETIC_MODEL:
        return []
    events: list[BridgeEvent] = []
    blocks = _as_list(getattr(message, "content", None))
    message_id = _text(getattr(message, "message_id", None))
    covered = streamed.seen if streamed is not None and streamed.message_id == message_id else ()
    for index, block in enumerate(blocks):
        block_id = _assistant_block_id(message_id, index) if len(blocks) > 1 else None
        kind = type(block).__name__
        if kind == "ThinkingBlock":
            thinking = _text(getattr(block, "thinking", None))
            if thinking:
                events.append(ReasoningText(turn_id, thinking, block_id, "reasoning" in covered))
        elif kind == "TextBlock":
            text = _text(getattr(block, "text", None))
            if text:
                events.append(
                    AssistantText(
                        turn_id,
                        text,
                        block=_assistant_block_id(message_id, index),
                        already_streamed="reply" in covered,
                    )
                )
        elif kind == "ToolUseBlock":
            events.append(
                ToolUse(
                    turn_id=turn_id,
                    tool_use_id=str(getattr(block, "id", "")),
                    name=str(getattr(block, "name", "")),
                    tool_input=_dict(getattr(block, "input", None)),
                )
            )
    return events


# meiva:note
# A child content frame names the parent call that launched it. The parent session projects
# only its own conversation, including separately dispatched task notifications.
# meiva:link base/lm/harness/claude/docs/claude.md
def is_subagent_message(message: object) -> bool:
    value = getattr(message, "parent_tool_use_id", None)
    return isinstance(value, str) and bool(value)


def _user(message: object, turn_id: str | None) -> list[BridgeEvent]:
    if turn_id is None:
        return []
    events: list[BridgeEvent] = []
    for block in _as_list(getattr(message, "content", None)):
        if type(block).__name__ != "ToolResultBlock":
            continue
        events.append(
            ToolResult(
                turn_id=turn_id,
                tool_use_id=str(getattr(block, "tool_use_id", "")),
                is_error=bool(getattr(block, "is_error", False)),
                content=_render(getattr(block, "content", None)),
            )
        )
    return events


def _rate_limit(message: object, turn_id: str | None) -> list[BridgeEvent]:
    info: object = getattr(message, "rate_limit_info", None)
    if info is None:
        return []
    top = RateLimitObserved(
        status=str(getattr(info, "status", "unknown")),
        utilization=_float_or_none(getattr(info, "utilization", None)),
        resets_at=_int_or_none(getattr(info, "resets_at", None)),
        rate_limit_type=_text(getattr(info, "rate_limit_type", None)),
        turn_id=turn_id,
        session_id=_text(getattr(message, "session_id", None)),
    )
    events = _unified_rate_limit_windows(info, top=top)
    seen_types = {event.rate_limit_type for event in events if isinstance(event, RateLimitObserved)}
    if not events or (top.utilization is not None and top.rate_limit_type not in seen_types):
        events.append(top)
    return events


def _unified_rate_limit_windows(info: object, *, top: RateLimitObserved) -> list[BridgeEvent]:
    raw: object = getattr(info, "raw", None)
    unified = raw.get("unifiedWindows") if is_object_dict(raw) else None
    if not is_object_dict(unified):
        return []
    events: list[BridgeEvent] = []
    for window_type, window in unified.items():
        if not is_object_dict(window):
            continue
        utilization = _float_or_none(window.get("utilization"))
        resets_at = _int_or_none(window.get("resetsAt"))
        if resets_at is None:
            resets_at = _int_or_none(window.get("resets_at"))
        if window_type == top.rate_limit_type:
            utilization = top.utilization if utilization is None else utilization
            resets_at = top.resets_at if resets_at is None else resets_at
        events.append(
            RateLimitObserved(
                status=_text(window.get("status")) or top.status,
                utilization=utilization,
                resets_at=resets_at,
                rate_limit_type=window_type,
                turn_id=top.turn_id,
                session_id=top.session_id,
            )
        )
    return events


# meiva:note
# A background task the CLI finished reports itself with a `task_notification`
# system message, which is a `SystemMessage` subclass whose class name is its own —
# the `SystemMessage` entry above therefore never sees it. The report is content
# that belongs to no turn of ours: the CLI either folded it into the turn that was
# running (that turn's model already read it) or answered it in a turn of its own.
# The CLI normally tells the agent itself, so it maps to `UnsolicitedOutput` to be recorded in the
# event stream; the session hands it to the sink only if no CLI turn answers it in time.
# meiva:link base/lm/harness/claude/docs/claude.md
def _task_notification(message: object, turn_id: str | None) -> list[BridgeEvent]:
    del turn_id
    task_id = _text(getattr(message, "task_id", None)) or "unknown"
    status = _text(getattr(message, "status", None)) or "unknown"
    lines = [f"Background task {task_id} reported {status}."]
    summary = _text(getattr(message, "summary", None))
    if summary:
        lines.append(summary)
    output_file = _text(getattr(message, "output_file", None))
    if output_file:
        lines.append(f"Output file: {output_file}")
    return [
        UnsolicitedOutput(
            source="task-notification",
            text="\n".join(lines),
            tool_use_id=_text(getattr(message, "tool_use_id", None)),
        )
    ]


# meiva:note
# The status a `task_updated` message reports, or None when it reports none: the
# adapter stops tracking the task it names, so a task that never reported `completed`
# is still stopped by `close()` rather than left running under a dead session.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
def task_update_status(message: object) -> str | None:
    return _text(_as_dict(getattr(message, "patch", None)).get("status"))


def _origin_kind(raw: object) -> str | None:
    kind = _as_dict(raw).get("kind")
    return kind if isinstance(kind, str) else None


_HANDLERS = {
    "SystemMessage": _system,
    "TaskNotificationMessage": _task_notification,
    "UserMessage": _user,
    "RateLimitEvent": _rate_limit,
}


# meiva:note
# Anthropic reports `input_tokens` as what was billed at the full rate: the
# uncached remainder. `cache_read_input_tokens` and `cache_creation_input_tokens`
# are charged separately and sit outside it, so the turn's total input is their
# sum — a live turn read as 8 in, 17391 cache-read, 6621 cache-write, which is a
# 24020-token prompt. Reporting the remainder alone understates the prompt and
# trips the pricing invariant that cached tokens cannot exceed input.
# meiva:link base/lm/harness/docs/harness.md
def _usage(raw: object) -> Usage:
    data = _as_dict(raw)
    cache_read = _int_or_zero(data.get("cache_read_input_tokens"))
    cache_creation = _int_or_zero(data.get("cache_creation_input_tokens"))
    return Usage(
        input_tokens=_int_or_zero(data.get("input_tokens")) + cache_read + cache_creation,
        output_tokens=_int_or_zero(data.get("output_tokens")),
        cache_creation_input_tokens=cache_creation,
        cache_read_input_tokens=cache_read,
    )


def _denials(raw: object) -> tuple[str, ...]:
    names: list[str] = []
    for item in _as_list(raw):
        if is_object_dict(item):
            data = item
            names.append(str(data.get("tool_name") or data.get("name") or data))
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
                data = block
                text = data.get("text")
                parts.append(text if isinstance(text, str) else str(data.get("type", "")))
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


def _text(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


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


def _float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
