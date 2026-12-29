"""The `batch` tool: its declaration, the parsed request, and the report of a run.

Nothing here touches the desktop. `session.py` runs the steps in order under one lease and stops
at the first failure, without a retry or a rollback, and records its progress in a `BatchRun`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from base.api_contracts.host.desktop.desktop_mcp import HOST_PARAM_NAME
from base.clock import Deadline
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

from .errors import ComputerUseError

# No step or closing snapshot starts once a batch has run this long. A peer host waits 45 s for the
# whole call and one helper call can take 30 s, so a step that starts just in time still answers.
MAX_BATCH_S = 12.0
MAX_STEPS = 20
_MAX_WAIT_MS = 12_000
# All text of a failed batch's reply, in UTF-8 bytes. Claude Code is reported to cut an error over
# about 4,000 characters down to its first hundred, which would lose the report.
FAILURE_TEXT_BYTES = 3_500
TIME_UP = f"ComputerUseError: the batch reached its {MAX_BATCH_S:g} s limit"

# mouse_down and mouse_up are left out because a failure between them would leave a button pressed;
# the reading tools because one call names a single capture file, which `snapshot` takes.
STEP_TOOLS = ("click", "move", "drag", "scroll", "type_text", "key", "ax_act", "focus_app")

# The snapshot arguments that add text of unbounded length.
_LONG_TEXT = frozenset({"include_ax_tree", "include_ocr"})
_MESSAGES = ("error", "snapshot_error", "snapshot_skipped")

# Raises when a tool would refuse these arguments. It must not call the helper.
ArgumentCheck = Callable[[str, dict[str, object]], None]


@dataclass(frozen=True)
class ToolStep:
    tool: str
    args: dict[str, object]


@dataclass(frozen=True)
class WaitStep:
    wait_ms: int


Step = ToolStep | WaitStep


@dataclass(frozen=True)
class Batch:
    steps: tuple[Step, ...]
    snapshot: dict[str, object] | None  # the closing snapshot's arguments, when one was asked for


def _step(where: str, raw: object) -> Step:
    if is_object_dict(raw) and raw.keys() == {"wait_ms"}:
        wait_ms = raw["wait_ms"]
        if isinstance(wait_ms, bool) or not isinstance(wait_ms, int):
            raise ComputerUseError(f"{where}.wait_ms must be an integer")
        if not 1 <= wait_ms <= _MAX_WAIT_MS:
            raise ComputerUseError(f"{where}.wait_ms must be from 1 to {_MAX_WAIT_MS}")
        return WaitStep(wait_ms)
    if not is_object_dict(raw) or raw.keys() != {"tool", "args"}:
        raise ComputerUseError(f"{where} must contain exactly tool and args, or only wait_ms")
    tool, args = raw["tool"], raw["args"]
    if not isinstance(tool, str) or tool not in STEP_TOOLS:
        raise ComputerUseError(f"{where}.tool must be one of {', '.join(STEP_TOOLS)}")
    return ToolStep(tool, _arguments(f"{where}.args", args))


def _arguments(where: str, raw: object) -> dict[str, object]:
    if not is_object_dict(raw):
        raise ComputerUseError(f"{where} must be an object")
    if HOST_PARAM_NAME in raw:
        raise ComputerUseError(f"{where} takes no host: set host on the batch, for all its steps")
    return raw


def read_steps(args: dict[str, object]) -> tuple[Step, ...]:
    """The steps in order. Checks their shape, not each tool's own arguments."""
    raw = args.get("steps")
    if not is_object_list(raw) or not 1 <= len(raw) <= MAX_STEPS:
        raise ComputerUseError(f"steps must be a list of 1 to {MAX_STEPS} steps")
    return tuple(_step(f"steps[{index}]", step) for index, step in enumerate(raw))


def _planned_ms(step: Step) -> float:
    """How long a step has asked to take: a wait, or a click's or key's hold."""
    if isinstance(step, WaitStep):
        return step.wait_ms
    held, count = step.args.get("duration_ms"), step.args.get("click_count")
    presses = 2 if step.args.get("double") else count if isinstance(count, int) else 1
    return held * presses if isinstance(held, (int, float)) else 0


def _check(where: str, check: ArgumentCheck, tool: str, args: dict[str, object]) -> None:
    try:
        check(tool, args)
    except (ComputerUseError, TypeError, ValueError) as exc:
        raise ComputerUseError(f"{where}: {exc}") from exc


def parse(args: dict[str, object], check: ArgumentCheck) -> Batch:
    """The request, refused as a whole if any part of it could be refused before it runs."""
    task_id = args.get("task_id")
    if isinstance(task_id, bool) or not isinstance(task_id, int | None):
        raise ComputerUseError("task_id must be an integer")
    # Each step and the snapshot is audited by its own arguments, so the task id joins them.
    shared = dict[str, object]() if task_id is None else {"task_id": task_id}
    steps: list[Step] = []
    for index, step in enumerate(read_steps(args)):
        if isinstance(step, WaitStep):
            steps.append(step)
            continue
        _check(f"steps[{index}] {step.tool}", check, step.tool, step.args)
        steps.append(ToolStep(step.tool, {**shared, **step.args}))
    planned = sum(map(_planned_ms, steps))
    if planned >= MAX_BATCH_S * 1000:
        raise ComputerUseError(
            f"the waits and holds of this batch add up to {planned:g} ms; "
            f"they must stay under {MAX_BATCH_S * 1000:g} ms"
        )
    snapshot = None
    if args.get("snapshot") is not None:
        snapshot = _arguments("snapshot", args["snapshot"])
        _check("snapshot", check, "snapshot", snapshot)
        snapshot = {**shared, **snapshot}
    return Batch(tuple(steps), snapshot)


@dataclass
class BatchRun:
    """How far a started batch got."""

    batch: Batch
    deadline: Deadline
    completed: int = 0
    results: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    error: str | None = None
    snapshot: dict[str, object] | None = None
    image: bytes | None = None
    snapshot_error: str | None = None
    snapshot_skipped: str | None = None

    @property
    def acted(self) -> bool:
        """Whether an action completed. Waiting changes nothing on the desktop."""
        return bool(self.results)

    def closing_snapshot(self) -> dict[str, object] | None:
        """The arguments to capture with. After a failure the reply has no room for long text."""
        wanted = self.batch.snapshot
        if wanted is None or self.error is None:
            return wanted
        return {name: value for name, value in wanted.items() if name not in _LONG_TEXT}

    def halt(self, error: str) -> None:
        """The batch lost control of the desktop. The first failure stays the reported one."""
        self.error = self.error or error
        self.snapshot = self.image = self.snapshot_error = None
        if self.batch.snapshot is not None:
            self.snapshot_skipped = error

    def report(self) -> dict[str, object]:
        report: dict[str, object] = {"ok": self.error is None, "completed_steps": self.completed}
        if self.error is not None:
            report |= {"failed_step_index": self.completed, "error": self.error}
        report["results"] = list(self.results)
        if self.snapshot_error is not None:
            report["snapshot_error"] = self.snapshot_error
        if self.snapshot_skipped is not None:
            report["snapshot_skipped"] = self.snapshot_skipped
        return report


def _text(block: object) -> str:
    text = block.get("text") if is_object_dict(block) else None
    return text if isinstance(text, str) else ""


def _size(text: str) -> int:
    return len(text.encode())


def _dump(report: dict[str, object]) -> str:
    return json.dumps(report, ensure_ascii=False)


def read_report(result: dict[str, object]) -> dict[str, object]:
    """The report in a batch's `CallToolResult`; empty when it carries none."""
    content = result.get("content")
    if not is_object_list(content) or not content:
        return {}
    try:
        report = object_of(json.loads, _text(content[0]))
    except ValueError:
        return {}
    return report if is_object_dict(report) else {}


def _longest_message(report: dict[str, object]) -> tuple[str, str]:
    messages = {name: text for name in _MESSAGES if isinstance(text := report.get(name), str)}
    return max(messages.items(), key=lambda message: len(message[1]), default=("", ""))


def fit_failure(result: dict[str, object]) -> dict[str, object]:
    """Trim a failed batch's report until all text of the reply fits FAILURE_TEXT_BYTES.

    The earliest results go first, then the end of the longest message. The origin host applies
    this again, because saving a peer's capture lengthens the snapshot block.
    """
    report, content = read_report(result), result.get("content")
    if result.get("isError") is not True or not report or not is_object_list(content):
        return result
    room = FAILURE_TEXT_BYTES - sum(_size(_text(block)) for block in content[1:])
    results, omitted = report.get("results"), report.get("results_omitted")
    kept = list(results) if is_object_list(results) else []
    dropped = omitted if isinstance(omitted, int) else 0
    while kept and _size(_dump(report)) > room:
        del kept[0]
        dropped += 1
        report |= {"results": kept, "results_omitted": dropped}
    while _size(_dump(report)) > room and len((message := _longest_message(report))[1]) > 16:
        name, text = message
        report[name] = text[: len(text) // 2] + "..."
    return {**result, "content": [{"type": "text", "text": _dump(report)}, *content[1:]]}


BATCH_TOOL_DECLARATION: dict[str, object] = {
    "name": "batch",
    "description": (
        "Run 1 to 20 desktop actions in order in one call, then optionally take a snapshot. Use "
        "it for a sequence you can already plan in full, such as focus_app, a shortcut, "
        "type_text, return. Each step is {tool, args}, where args are that tool's own arguments "
        "(without host), or {wait_ms}. Coordinates and eN ids come from what you saw before this "
        "call: do not put an action that changes the layout in the same batch as a click that "
        "depends on the new layout. Nothing waits for the screen to refresh; add an explicit "
        "wait_ms where the app needs time. All steps are checked before the first one runs, and "
        "an invalid one means none ran. The batch keeps control from the first step to the last, "
        "so no other agent acts in between. Background steps (ax_act, click with a window frame, "
        "type_text and key with target) take control of their app alone if the batch has no other "
        "kind of action, and then all of them must act on that one app. It stops at the first failing step without retrying "
        "or undoing anything; the failing step may have taken partial effect. Waits and "
        "duration_ms holds must add up to less than 12 s, and no step starts after 12 s. "
        "snapshot takes the snapshot tool's arguments and captures the screen after the last "
        "step, also when a step failed (then without ax_tree and ocr text). It is skipped, with "
        "snapshot_skipped, when the user stopped the batch, control was released or the 12 s "
        "ran out. Returns ok, completed_steps and one result per completed action; a failure "
        "is an error reply with failed_step_index and error, where results_omitted counts the "
        "earliest results left out. The snapshot follows as a second text block with its own "
        "path, then the image."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS,
                "items": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {
                                "tool": {"type": "string", "enum": list(STEP_TOOLS)},
                                "args": {"type": "object"},
                            },
                            "required": ["tool", "args"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "wait_ms": {
                                    "type": "integer",
                                    "minimum": 1,
                                    "maximum": _MAX_WAIT_MS,
                                },
                            },
                            "required": ["wait_ms"],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
            "snapshot": {"type": "object"},
            "task_id": {"type": "integer"},
        },
        "required": ["steps"],
        "additionalProperties": False,
    },
}
