from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.delivery import InputBlock, TextBlock
from base.lm.harness.events import HarnessCause, ToolResult, ToolUse, Usage


def validate_envelope(payload: object) -> dict[str, object]:
    if not is_object_dict(payload) or payload.get("jsonrpc") != "2.0":
        raise ValueError("agy stdout contains a frame outside JSON-RPC 2.0")
    request_id = payload.get("id")
    if request_id is not None and type(request_id) not in (int, float, str):
        raise ValueError("invalid JSON-RPC id")
    if "method" in payload:
        _validate_request(payload)
    else:
        _validate_response(payload)
    return payload


def _validate_request(payload: dict[str, object]) -> None:
    method = payload["method"]
    if not isinstance(method, str) or not method or "result" in payload or "error" in payload:
        raise ValueError("invalid JSON-RPC request")
    if "params" in payload and not isinstance(payload["params"], (list, dict)):
        raise ValueError("invalid JSON-RPC params")


def _validate_response(payload: dict[str, object]) -> None:
    if "id" not in payload or ("result" in payload) == ("error" in payload):
        raise ValueError("JSON-RPC response requires an id and exactly one of result or error")
    if "error" in payload:
        error = payload["error"]
        if (
            not is_object_dict(error)
            or type(error.get("code")) is not int
            or not isinstance(error.get("message"), str)
        ):
            raise ValueError("invalid JSON-RPC error")


def prompt_blocks(blocks: Sequence[InputBlock]) -> list[dict[str, str]]:
    return [
        {"type": "text", "text": block.text}
        if isinstance(block, TextBlock)
        else {"type": "image", "mimeType": block.mime_type, "data": block.data_base64}
        for block in blocks
    ]


_LEGACY_MARKER = re.compile(r"<!-- meiva-input:([a-f0-9]{64}) -->")


def split_legacy_marker(text: str) -> tuple[str | None, str]:
    first, _, rest = text.partition("\n")
    found = _LEGACY_MARKER.fullmatch(first)
    return (found.group(1), rest.strip()) if found else (None, text)


def content_text(content: object) -> str:
    if is_object_dict(content) and content.get("type") == "text":
        text = content.get("text")
        if isinstance(text, str):
            return text
    return ""


@dataclass(frozen=True, slots=True)
class ToolCall:
    use: ToolUse

    @classmethod
    def from_update(cls, update: dict[str, object], *, turn_id: str, tool_id: str) -> ToolCall:
        name = update.get("name") or update.get("title")
        raw = update.get("rawInput", update.get("args"))
        return cls(
            ToolUse(
                turn_id,
                tool_id,
                name if isinstance(name, str) else "unknown",
                raw if is_object_dict(raw) else {},
            )
        )

    def result(self, update: dict[str, object]) -> ToolResult | None:
        status = update.get("status")
        if status not in ("completed", "failed"):
            return None
        output = update.get("rawOutput")
        if is_object_dict(output):
            exit_code = output.get("exit_code")
            is_error = bool(output.get("error")) or (type(exit_code) is int and exit_code != 0)
        else:
            is_error = False
        chunks = update.get("content")
        text = ""
        if is_object_list(chunks):
            text = "\n".join(
                content_text(chunk.get("content")) for chunk in chunks if is_object_dict(chunk)
            )
        if not text and output is not None:
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        return ToolResult(
            self.use.turn_id, self.use.tool_use_id, status == "failed" or is_error, text
        )


class UnrecognisedError(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


_RESTART_MARKER = "have been stopped due to server restart"
_REMINDER_BLOCK = re.compile(
    r"\A(?:The following is a <SYSTEM_MESSAGE>[^\n]*\n)?"
    r"\s*<SYSTEM_MESSAGE>\s*Reminder:[ \t]*(?!\s*</?SYSTEM_MESSAGE>)\S"
    r"(?:(?!</?SYSTEM_MESSAGE>).)*</SYSTEM_MESSAGE>\s*\Z",
    re.DOTALL,
)
_ENVELOPE = re.compile(
    r"\A\[Message\] timestamp=(\S+) sender=(\S+) priority=(\S+) content=(.*)\Z", re.DOTALL
)
_TASK_SENDER = re.compile(r"/task-\d+\Z")
_TASK_FINISHED = 'Task id "'
_TASK_STILL_RUNNING = "Background command is still running after "


@dataclass(frozen=True, slots=True)
class SystemNotice:
    text: str
    cause: HarnessCause
    sender: str


def classify_system_message(content: str) -> SystemNotice | None:
    if "[Notice]" in content and _RESTART_MARKER in content:
        return None
    wrapped = re.search(
        r"<SYSTEM_MESSAGE>\s*(\[Message\].*?)\s*</SYSTEM_MESSAGE>", content, re.DOTALL
    )
    envelope = wrapped.group(1) if wrapped is not None else content
    found = _ENVELOPE.match(envelope)
    if found is None:
        if wrapped is None and _REMINDER_BLOCK.match(content) is not None:
            return None
        raise UnrecognisedError(f"system_message:{envelope.split(maxsplit=1)[0]}")
    sender, text = found.group(2), found.group(4).strip()
    if sender == "system":
        return None
    if not text:
        raise UnrecognisedError("system_message:empty")
    return SystemNotice(text=text, cause=_cause(sender, text), sender=sender)


def _cause(sender: str, text: str) -> HarnessCause:
    if _TASK_SENDER.search(sender):
        return (
            HarnessCause.BACKGROUND_TASK
            if text.startswith((_TASK_FINISHED, _TASK_STILL_RUNNING))
            else HarnessCause.SCHEDULED_WAKE
        )
    if sender == "system":
        return HarnessCause.UNKNOWN
    return HarnessCause.BACKGROUND_TASK


class PlannerRowCodec:
    @staticmethod
    def text_update(text: str) -> dict[str, object]:
        return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}

    @staticmethod
    def launched_command(row: dict[str, object]) -> str | None:
        content, step = row.get("content"), row.get("step_index")
        if row.get("source") != "MODEL" or row.get("status") != "RUNNING":
            return None
        if not isinstance(content, str) or type(step) is not int:
            return None
        header, _, body = content.partition("\n")
        line = body.partition("\n")[0]
        prefix = "Tool is running as a background task with task id: "
        task = line.removeprefix(prefix)
        if (
            header.startswith("Created At: ")
            and line.startswith(prefix)
            and task.endswith(f"/task-{step}")
            and len(task.split()) == 1
        ):
            return task
        return None

    @staticmethod
    def tool_calls(row: dict[str, object]) -> Iterator[dict[str, object]]:
        calls = row.get("tool_calls")
        if is_object_list(calls):
            yield from (call for call in calls if is_object_dict(call))

    @staticmethod
    def matches_call(frame: dict[str, object], call: dict[str, object]) -> bool:
        return (frame.get("name") or frame.get("title")) == call.get("name") and (
            frame.get("rawInput", frame.get("args")) or {}
        ) == (call.get("args") or {})

    @staticmethod
    def has_tokens(row: dict[str, object]) -> bool:
        return type(row.get("input_tokens")) is int and type(row.get("output_tokens")) is int

    @staticmethod
    def tokens(row: dict[str, object]) -> Usage:
        cached = _nonnegative_tokens(row.get("cache_read_tokens"))
        return Usage(
            _nonnegative_tokens(row.get("input_tokens")) + cached,
            _nonnegative_tokens(row.get("output_tokens")),
            cache_read_input_tokens=cached,
        )

    @classmethod
    def step_usage(cls, rows: Sequence[dict[str, object]]) -> tuple[Usage, ...]:
        if not all(cls.has_tokens(row) for row in rows):
            return ()
        return tuple(cls.tokens(row) for row in rows)


def _nonnegative_tokens(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0
