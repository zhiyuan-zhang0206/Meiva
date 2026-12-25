from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.transcript.text import (
    ROW_KEY,
    background_notice,
    completed_at_stamp,
    legacy_marker_digest,
    user_text,
    without_stamps,
)
from base.lm.harness.antigravity.transcript.timing import duration_ms
from base.lm.harness.antigravity.wire.acp import (
    UnrecognisedError,
    classify_system_message,
    planner_block_key,
)
from base.lm.harness.session.transcript import RawRow, stamp_of
from base.lm.harness.session.transcript.entries import (
    AgentText,
    Anomaly,
    AnomalyKind,
    AnyEntry,
    Compaction,
    Failure,
    HumanInput,
    Notice,
    Order,
    Reasoning,
    ToolCall,
    ToolResult,
    ToolStatus,
)

_PLANNER_NON_DONE_STATUSES = frozenset(
    {"GENERATING", "RUNNING", "CANCELED", "CANCELLED", "ERROR", "FAILED"}
)
_INPUT_WIRE = "agy-input:"
_MAX_STEP_CALL_CACHE = 1024
# The CLI's own lines before a command's output: time stamps, a truncation notice, the exit code.
# Anchored at the start so that the same words printed by a command are not read as the result.
_EXIT_HEADER = re.compile(
    r"\A(?:(?:Created|Completed) At:[^\n]*\n)*(?:[ \t]*\n)*"
    r"(?:The tool's output was truncated[^\n]*\n\nHere is a preview[^\n]*\n(?:[ \t]*\n)?)?"
    r"[ \t]*Command exited with code (-?\d+)"
)


def wire_id(key: str) -> str:
    return f"{_INPUT_WIRE}{hashlib.sha256(key.encode()).hexdigest()}"


def _valid_step(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _unknown(key: str, order: Order, detail: str) -> Anomaly:
    return Anomaly(
        key=f"{key}:unknown", order=order, anomaly=AnomalyKind.UNKNOWN_TYPE, detail=detail
    )


def input_wire(row: Mapping[str, object]) -> str | None:
    key, content = row.get(ROW_KEY), row.get("content")
    if ROW_KEY in row:
        return wire_id(key) if isinstance(key, str) else None
    digest = legacy_marker_digest(content) if isinstance(content, str) else None
    return None if digest is None else f"{_INPUT_WIRE}{digest}"


def _reasoning_completed_at(stamp: datetime | None, duration_ms: int | None) -> str | None:
    if stamp is None:
        return None
    return (stamp + timedelta(milliseconds=duration_ms or 0)).astimezone(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class Call:
    id: str


@dataclass(frozen=True, slots=True)
class ParseState:
    calls: tuple[Call, ...] = ()
    planner_step: int | None = None
    used: frozenset[int] = frozenset()
    calls_by_step: Mapping[int, Call] = field(default_factory=dict[int, Call])


def _match_call(
    state: ParseState, row: Mapping[str, object], offset: int
) -> tuple[ParseState, Call]:
    step = _valid_step(row.get("step_index"))
    if not state.calls:
        if step is not None and (prior := state.calls_by_step.get(step)) is not None:
            return state, prior
        return state, Call(f"agy:before:{offset}")
    if step is not None and state.planner_step is not None:
        call_offset = step - state.planner_step - 1
        if 0 <= call_offset < len(state.calls):
            next_state = ParseState(
                calls=state.calls,
                planner_step=state.planner_step,
                used=state.used | {call_offset},
                calls_by_step=state.calls_by_step,
            )
            return next_state, state.calls[call_offset]
        if step < state.planner_step:
            return state, state.calls_by_step.get(step) or Call(f"agy:before:{offset}")
    for idx in range(len(state.calls)):
        if idx not in state.used:
            next_state = ParseState(
                calls=state.calls,
                planner_step=state.planner_step,
                used=state.used | {idx},
                calls_by_step=state.calls_by_step,
            )
            return next_state, state.calls[idx]
    return state, state.calls[-1]


def _generic_status(status: object, exit_code: object, text: str) -> ToolStatus:
    """A command that exits nonzero still has a `DONE` row, so its exit code decides."""
    if status in ("CANCELED", "CANCELLED"):
        return ToolStatus.ABORTED
    if status in ("ERROR", "INVALID"):
        return ToolStatus.ERROR
    if status == "RUNNING":
        return ToolStatus.BACKGROUND
    if type(exit_code) is not int:
        # Rows without the `exit_code` field say it only in the header above the output.
        header = _EXIT_HEADER.match(text)
        exit_code = 0 if header is None else int(header.group(1))
    return ToolStatus.ERROR if exit_code else ToolStatus.OK


def _parse_generic(
    state: ParseState,
    offset: int,
    row: Mapping[str, object],
    text: str,
    stamp: datetime | None,
) -> tuple[ParseState, tuple[AnyEntry, ...]]:
    status = row.get("status")
    key, order = f"agy:{offset}", Order(offset)
    if status not in ("DONE", "RUNNING", "ERROR", "INVALID", "CANCELED", "CANCELLED"):
        return state, (_unknown(key, order, "GENERIC.status"),)
    next_state, call = _match_call(state, row, offset)
    error = row.get("error")
    shown = background_notice(text) if status == "RUNNING" else without_stamps(text)
    if status in ("ERROR", "INVALID") and isinstance(error, str) and error not in shown:
        shown = f"{shown}\n{error}".strip()
    completed = stamp_of(completed_at_stamp(text))
    result_at = (
        completed.astimezone(UTC).isoformat()
        if completed is not None and (stamp is None or completed >= stamp)
        else None
    )
    return next_state, (
        ToolResult(
            key=key,
            order=order,
            at=result_at,
            call_id=call.id,
            content=shown,
            status=_generic_status(status, row.get("exit_code"), text),
        ),
    )


def _parse_planner(
    state: ParseState,
    offset: int,
    row: Mapping[str, object],
    stamp: datetime | None,
    at: str | None,
) -> tuple[ParseState, tuple[AnyEntry, ...]]:
    key = planner_block_key(offset, "content")
    found: list[AnyEntry] = []
    thinking, text = row.get("thinking"), row.get("content")
    if isinstance(thinking, str) and thinking.strip():
        measured_ms = duration_ms(row.get("thinkingDuration"))
        block = planner_block_key(offset, "thinking")
        found.append(
            Reasoning(
                key=block,
                order=Order(offset),
                at=_reasoning_completed_at(stamp, measured_ms),
                text=thinking.strip(),
                duration_ms=measured_ms,
                block=block,
            )
        )
    if isinstance(text, str) and text.strip():
        found.append(
            AgentText(key=key, order=Order(offset, 1), at=at, text=text.strip(), block=key)
        )
    raw = row.get("tool_calls", [])
    if not is_object_list(raw):
        reset = ParseState(calls_by_step=state.calls_by_step)
        return reset, (*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_calls"))
    calls: list[Call] = []
    for index, call in enumerate(raw):
        if not is_object_dict(call):
            reset = ParseState(calls_by_step=state.calls_by_step)
            return reset, (*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_call"))
        name = call.get("name")
        empty_args: dict[str, object] = {}
        raw_args: object = call.get("args", empty_args)
        if not isinstance(name, str) or not is_object_dict(raw_args):
            reset = ParseState(calls_by_step=state.calls_by_step)
            return reset, (*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_call"))
        args = raw_args
        call_id = planner_block_key(offset, "tool", index)
        calls.append(Call(call_id))
        found.append(
            ToolCall(
                key=call_id,
                order=Order(offset, index + 2),
                call_id=call_id,
                name=name,
                tool_input=args,
            )
        )
    planner_step = _valid_step(row.get("step_index"))
    by_step = dict(state.calls_by_step)
    if planner_step is not None:
        for index, item in enumerate(calls):
            by_step[planner_step + 1 + index] = item
            if len(by_step) > _MAX_STEP_CALL_CACHE:
                del by_step[next(iter(by_step))]
    next_state = ParseState(
        calls=tuple(calls),
        planner_step=planner_step,
        used=frozenset(),
        calls_by_step=by_step,
    )
    return next_state, tuple(found)


def _parse_done(
    state: ParseState,
    offset: int,
    row: Mapping[str, object],
    text: str,
    stamp: datetime | None,
    at: str | None,
) -> tuple[ParseState, tuple[AnyEntry, ...]]:
    kind = row.get("type")
    key, order = f"agy:{offset}", Order(offset)
    if kind == "USER_INPUT":
        wire = input_wire(row) or f"agy-unmarked:{offset}"
        return state, (HumanInput(key=key, order=order, at=at, wire_id=wire, text=user_text(text)),)
    if kind == "PLANNER_RESPONSE":
        return _parse_planner(state, offset, row, stamp, at)
    if kind == "SYSTEM_MESSAGE":
        try:
            notice = classify_system_message(text)
        except UnrecognisedError:
            return state, (_unknown(key, order, "SYSTEM_MESSAGE.envelope"),)
        if notice is None:
            return state, ()
        return state, (Notice(key=key, order=order, at=at, text=notice.text, cause=notice.cause),)
    if kind == "CHECKPOINT":
        return state, (Compaction(key=key, order=order, at=at),)
    if kind == "ERROR_MESSAGE":
        error = row.get("error")
        if not isinstance(error, str) or not error:
            return state, (_unknown(key, order, "ERROR_MESSAGE.error"),)
        return state, (Failure(key=key, order=order, at=at, message=error),)
    return state, (_unknown(key, order, str(kind)),)


def parse_row(
    state: ParseState, raw: Mapping[str, object], *, offset: int
) -> tuple[ParseState, tuple[AnyEntry, ...]]:
    kind, status = raw.get("type"), raw.get("status")
    key, order = f"agy:{offset}", Order(offset)
    stamp = stamp_of(raw.get("created_at"))
    content = raw.get("content")
    text = content if isinstance(content, str) else ""
    if stamp is None and raw.get("created_at") is not None:
        return state, (_unknown(key, order, "created_at"),)
    at = stamp.astimezone(UTC).isoformat() if stamp is not None else None
    if kind in ("GENERIC", "USER_INPUT", "SYSTEM_MESSAGE") and not isinstance(content, str):
        return state, (_unknown(key, order, f"{kind}.content"),)
    if kind == "GENERIC":
        return _parse_generic(state, offset, raw, text, stamp)
    if kind == "PLANNER_RESPONSE" and status in _PLANNER_NON_DONE_STATUSES:
        return state, ()
    if status != "DONE":
        return state, (_unknown(key, order, f"{kind}.status"),)
    return _parse_done(state, offset, raw, text, stamp, at)


def parse_rows(
    state: ParseState, rows: Iterable[RawRow]
) -> tuple[ParseState, tuple[AnyEntry, ...]]:
    entries: list[AnyEntry] = []
    for row in rows:
        if row.row is None:
            entries.append(
                Anomaly(
                    key=f"agy:{row.start}:bad",
                    order=Order(row.start),
                    anomaly=AnomalyKind.BAD_ROW,
                    detail=row.bad or "invalid_row",
                )
            )
            continue
        state, parsed = parse_row(state, row.row, offset=row.start)
        entries.extend(parsed)
    return state, tuple(entries)
