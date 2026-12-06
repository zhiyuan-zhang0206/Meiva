from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.delivery import InputBlock, TextBlock
from base.lm.harness.events import HarnessCause, ToolResult, ToolUse, Usage

Evidence = tuple[int, str, int]


def planner_block_key(offset: int, field: str, ordinal: int = 0) -> str:
    prefix = f"agy:{offset}"
    if field == "tool":
        return f"{prefix}:call:{ordinal}"
    if field == "thinking":
        return f"{prefix}:thinking"
    if field == "content":
        return prefix
    raise ValueError(f"Unexpected planner block field {field!r}")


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
    def from_update(
        cls, update: dict[str, object], *, turn_id: str, tool_id: str, block: str | None = None
    ) -> ToolCall:
        name = update.get("name") or update.get("title")
        raw = update.get("rawInput", update.get("args"))
        return cls(
            ToolUse(
                turn_id,
                tool_id,
                name if isinstance(name, str) else "unknown",
                raw if is_object_dict(raw) else {},
                block=block,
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
            self.use.turn_id,
            self.use.tool_use_id,
            status == "failed" or is_error,
            text,
            block=self.use.block,
        )


class UnrecognisedError(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


_RESTART_MARKER = "have been stopped due to server restart"
_HIDDEN_SYSTEM_BLOCK = re.compile(
    r"\A(?:The following is a <SYSTEM_MESSAGE>[^\n]*\n)?"
    r"\s*<SYSTEM_MESSAGE>\s*(?:Reminder:|Plan mode is off:|\[plan review\] Plan mode is on:)"
    r"[ \t]*(?!\s*</?SYSTEM_MESSAGE>)\S"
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
        if wrapped is None and _HIDDEN_SYSTEM_BLOCK.match(content) is not None:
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

    @staticmethod
    def streamed_remainder(streamed: str, text: str) -> str | None:
        if text == streamed or text.strip() == streamed.strip():
            return ""
        if text.startswith(streamed):
            return text[len(streamed) :]
        stripped = streamed.lstrip()
        if stripped and text.startswith(stripped):
            return text[len(stripped) :]
        return None

    @staticmethod
    def consume_pending_text(pending: deque[dict[str, object]], remainder: str) -> bool:
        target = remainder.strip()
        if not target:
            return True
        frames = list(pending)
        chunks: list[int] = []
        built = ""
        for index, frame in enumerate(frames):
            if frame.get("sessionUpdate") != "agent_message_chunk":
                continue
            candidate = built + content_text(frame.get("content"))
            if target.startswith(candidate.strip()):
                built = candidate
                chunks.append(index)
                if built.strip() == target:
                    consumed = set(chunks)
                    pending.clear()
                    pending.extend(frame for i, frame in enumerate(frames) if i not in consumed)
                    return True
            else:
                break
        return False


def _nonnegative_tokens(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


@dataclass(frozen=True, slots=True)
class PromptUsage:
    input: int
    output: int
    cached_read: int
    cached_write: int
    thought: int
    thought_is_additional: bool = False

    @classmethod
    def from_result(cls, usage: object) -> PromptUsage | None:
        if not is_object_dict(usage) or not all(
            type(usage.get(name)) is int for name in ("inputTokens", "outputTokens")
        ):
            return None
        report = cls(
            _nonnegative_tokens(usage.get("inputTokens")),
            _nonnegative_tokens(usage.get("outputTokens")),
            _nonnegative_tokens(usage.get("cachedReadTokens")),
            _nonnegative_tokens(usage.get("cachedWriteTokens")),
            _nonnegative_tokens(usage.get("thoughtTokens")),
        )
        total = usage.get("totalTokens")
        input_total = report.input + report.cached_read + report.cached_write
        if (
            report.thought
            and type(total) is int
            and total == input_total + report.output + report.thought
        ):
            return replace(report, thought_is_additional=True)
        return report

    @property
    def additional_thought(self) -> int:
        return self.thought if self.thought_is_additional else 0

    def billed(self) -> Usage:
        return Usage(
            self.input + self.cached_read + self.cached_write,
            self.output + self.additional_thought,
            self.cached_write,
            self.cached_read,
        )
