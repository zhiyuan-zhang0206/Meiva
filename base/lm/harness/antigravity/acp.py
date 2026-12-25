from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

from base.api_contracts.harness.arp.events import HarnessCause, ToolResult, ToolUse, Usage
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.delivery import InputBlock, TextBlock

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


# agy strips ASCII control bytes (observed with U+0008 backspace) when writing USER_INPUT to the
# transcript. Dropping non-whitespace C0/DEL control bytes before both hashing and sending keeps
# meiva-inputs.jsonl digests aligned with what the CLI records. Tab, LF and CR are preserved.
_STRIPPED_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def prompt_blocks(blocks: Sequence[InputBlock]) -> list[dict[str, str]]:
    return [
        {"type": "text", "text": _STRIPPED_CONTROL_CHARS.sub("", block.text)}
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
        cls,
        update: dict[str, object],
        *,
        turn_id: str,
        tool_id: str,
        block: str | None = None,
        input_key: str | None = None,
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
                record_input_key=input_key,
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
    r"\s*<SYSTEM_MESSAGE>\s*(?:Reminder:|Plan mode is off:|\[plan review\] Plan mode is on:|\[plan review due\])"
    r"[ \t]*(?!\s*</?SYSTEM_MESSAGE>)\S"
    r"(?:(?!</?SYSTEM_MESSAGE>).)*</SYSTEM_MESSAGE>\s*\Z",
    re.DOTALL,
)
_ENVELOPE = re.compile(
    r"\A\[Message\] timestamp=(\S+) sender=(\S+) priority=(\S+) content=(.*)\Z", re.DOTALL
)
_SYSTEM_MESSAGE_PREFACE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
_NATIVE_WRAPPED_MESSAGE = re.compile(
    rf"(?:{re.escape(_SYSTEM_MESSAGE_PREFACE)}\s*)?"
    r"<SYSTEM_MESSAGE>\s*(\[Message\].*?)\s*</SYSTEM_MESSAGE>",
    re.DOTALL,
)
_TRUNCATED_WRAPPED_MESSAGE = re.compile(
    r"\A(?:The following is a <SYSTEM_MESSAGE>[^\n]*\n)?"
    r"\s*<SYSTEM_MESSAGE>\s*(\[Message\] timestamp=\S+ sender=\S+ priority=\S+ content=.*)\Z",
    re.DOTALL,
)
_TASK_SENDER = re.compile(r"/task-\d+\Z")
_TASK_FINISHED = 'Task id "'
_TASK_STILL_RUNNING = "Background command is still running after "


def _is_task_sender(sender: str) -> bool:
    return _TASK_SENDER.search(sender) is not None


@dataclass(frozen=True, slots=True)
class SystemNotice:
    text: str
    cause: HarnessCause
    sender: str

    @property
    def is_task_sender(self) -> bool:
        return _is_task_sender(self.sender)


def classify_system_message(content: str, *, exact_envelope: bool = False) -> SystemNotice | None:
    if "[Notice]" in content and _RESTART_MARKER in content:
        return None
    wrapped = (
        _NATIVE_WRAPPED_MESSAGE.fullmatch(content.strip())
        if exact_envelope
        else re.search(
            r"<SYSTEM_MESSAGE>\s*(\[Message\].*?)\s*</SYSTEM_MESSAGE>", content, re.DOTALL
        )
    )
    if wrapped is None and not exact_envelope:
        wrapped = _TRUNCATED_WRAPPED_MESSAGE.match(content.strip())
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
    if _is_task_sender(sender):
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
        norm_streamed = streamed.replace("\r\n", "\n")
        norm_text = text.replace("\r\n", "\n")
        if norm_text == norm_streamed or norm_text.strip() == norm_streamed.strip():
            return ""
        if not norm_streamed.strip():
            return norm_text
        if norm_text.startswith(norm_streamed):
            return norm_text[len(norm_streamed) :]
        stripped = norm_streamed.lstrip()
        if norm_text.startswith(stripped):
            return norm_text[len(stripped) :]
        return None

    @staticmethod
    def consume_pending_text(pending: deque[dict[str, object]], remainder: str) -> bool:
        target = remainder.replace("\r\n", "\n").strip()
        frames = list(pending)
        index = 0
        if target:
            built = ""
            matched = False
            while index < len(frames):
                frame = frames[index]
                if frame.get("sessionUpdate") != "agent_message_chunk":
                    break
                candidate = built + content_text(frame.get("content")).replace("\r\n", "\n")
                if not target.startswith(candidate.strip()):
                    break
                built = candidate
                index += 1
                if built.strip() == target:
                    matched = True
                    break
            if not matched:
                return False
        while index < len(frames):
            frame = frames[index]
            if frame.get("sessionUpdate") != "agent_message_chunk":
                break
            if content_text(frame.get("content")).strip():
                break
            index += 1
        for _ in range(index):
            _ = pending.popleft()
        return True

    @staticmethod
    def reconcile_unseen_unkeyed(
        unseen: list[str],
        candidates: Sequence[tuple[Evidence, str]],
        seen: set[Evidence],
    ) -> None:
        cursor = 0
        while unseen and cursor < len(candidates):
            expected = unseen[0].replace("\r\n", "\n").strip()
            matched = False
            for idx in range(cursor, len(candidates)):
                evidence, text = candidates[idx]
                if text.replace("\r\n", "\n").strip() == expected:
                    seen.add(evidence)
                    _ = unseen.pop(0)
                    cursor = idx + 1
                    matched = True
                    break
            if not matched:
                break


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

    def visible(self) -> Usage:
        return Usage(
            self.input + self.cached_read, self.output, cache_read_input_tokens=self.cached_read
        )

    @classmethod
    def covers_cumulative(
        cls, reports: Sequence[PromptUsage], steps: Sequence[Usage], recorded: Usage
    ) -> bool:
        return (
            bool(reports)
            and reports[-1].visible() == recorded
            and all(
                _end_of_span(report.visible(), steps[:-1], 0) is not None for report in reports[:-1]
            )
        )

    @classmethod
    def covers_disjoint(cls, reports: Sequence[PromptUsage], steps: Sequence[Usage]) -> bool:
        cursor = 0
        for report in reports:
            end = _end_of_span(report.visible(), steps, cursor)
            if end is None:
                return False
            cursor = end
        return cursor == len(steps)

    @classmethod
    def matched_extras(cls, reports: Sequence[PromptUsage], steps: Sequence[Usage]) -> Usage:
        cursor = 0
        extras = Usage()
        for report in reports:
            match = _match_usage(report.visible(), steps, cursor)
            if match is not None:
                cursor = match
                extras += Usage(report.cached_write, report.additional_thought, report.cached_write)
        return extras


def _end_of_span(target: Usage, steps: Sequence[Usage], start: int) -> int | None:
    running = Usage()
    for index in range(start, len(steps)):
        running += steps[index]
        if running == target:
            return index + 1
    return None


def _match_usage(target: Usage, steps: Sequence[Usage], cursor: int) -> int | None:
    for start in range(cursor, len(steps)):
        running = Usage()
        for end in range(start, len(steps)):
            running += steps[end]
            if running == target:
                return end + 1
            if running.input_tokens > target.input_tokens:
                break
    return None
