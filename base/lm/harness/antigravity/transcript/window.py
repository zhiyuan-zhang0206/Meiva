from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.acp import (
    UnrecognisedError,
    classify_system_message,
    planner_block_key,
)
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.antigravity.transcript.text import (
    background_notice,
    completed_at_stamp,
    legacy_marker_digest,
    user_text,
    without_stamps,
)
from base.lm.harness.delivery import home_in
from base.lm.harness.session.transcript.entries import (
    AgentText,
    Anomaly,
    AnomalyKind,
    AnyEntry,
    Compaction,
    Failure,
    HumanInput,
    InputRow,
    Notice,
    Order,
    Reasoning,
    ToolCall,
    ToolResult,
    ToolStatus,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows, stamp_of

CLI = "Antigravity"

_PLANNER_NON_DONE_STATUSES = frozenset(
    {"GENERATING", "RUNNING", "CANCELED", "CANCELLED", "ERROR", "FAILED"}
)


_INPUT_WIRE = "agy-input:"


def wire_id(key: str) -> str:
    return f"{_INPUT_WIRE}{hashlib.sha256(key.encode()).hexdigest()}"


def record_location(environ: Mapping[str, str]) -> str:
    return str(Path(home_in(environ)) / ".gemini/antigravity-cli/brain")


def session_file(environ: Mapping[str, str], conversation_id: str) -> Path | None:
    path = (
        Path(record_location(environ))
        / conversation_id
        / ".system_generated/logs/transcript_full.jsonl"
    )
    return path if path.is_file() else None


@dataclass(frozen=True, slots=True)
class Call:
    id: str


_MAX_STEP_CALL_CACHE = 1024


def _valid_step(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


# meiva:note
# File offsets are identities; step_index can repeat or go backwards. Results follow calls in file order,
# including through intervening task notices. When step_index falls within the current planner's tool_calls
# span, match that exact call slot; when step_index predates the current planner (late background task update),
# resolve against cached earlier steps instead of consuming a current call slot.
# The old event writer is not a fallback for a row this reader cannot recognise. A row it cannot use is reported once
# per kind by the `UnreadRows` of the process that reads.
class EntryParser:
    pending_calls = False

    def __init__(self, unread: UnreadRows) -> None:
        self._calls: tuple[Call, ...] = ()
        self._planner_step: int | None = None
        self._used: set[int] = set()
        self._calls_by_step: dict[int, Call] = {}
        self._result = 0
        self._unread = unread

    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]:
        found: list[AnyEntry] = []
        for row in rows:
            entries = self._row(row)
            for entry in entries:
                if isinstance(entry, Anomaly):
                    self._unread.report(CLI, entry)
                else:
                    found.append(entry)
        return tuple(found)

    def _row(self, file: FileRow) -> list[AnyEntry]:
        row = file.row
        kind, status = row.get("type"), row.get("status")
        key, order = f"agy:{file.offset}", Order(file.offset)
        stamp = stamp_of(row.get("created_at"))
        content = row.get("content")
        text = content if isinstance(content, str) else ""
        if stamp is None and row.get("created_at") is not None:
            return [_unknown(key, order, "created_at")]
        at = stamp.isoformat() if stamp is not None else None
        if kind in ("GENERIC", "USER_INPUT", "SYSTEM_MESSAGE") and not isinstance(content, str):
            return [_unknown(key, order, f"{kind}.content")]
        if kind == "GENERIC":
            return self._generic(file, text, stamp)
        if kind == "PLANNER_RESPONSE" and status in _PLANNER_NON_DONE_STATUSES:
            return []
        if status != "DONE":
            return [_unknown(key, order, f"{kind}.status")]
        return self._done(file, text, stamp, at)

    def _done(
        self,
        file: FileRow,
        text: str,
        stamp: datetime | None,
        at: str | None,
    ) -> list[AnyEntry]:
        row = file.row
        kind = row.get("type")
        key, order = f"agy:{file.offset}", Order(file.offset)
        if kind == "USER_INPUT":
            wire = _input_wire(row) or f"agy-unmarked:{file.offset}"
            return [HumanInput(key=key, order=order, at=at, wire_id=wire, text=user_text(text))]
        if kind == "PLANNER_RESPONSE":
            return self._planner(file.offset, row, stamp, at)
        if kind == "SYSTEM_MESSAGE":
            try:
                notice = classify_system_message(text)
            except UnrecognisedError:
                return [_unknown(key, order, "SYSTEM_MESSAGE.envelope")]
            if notice is None:
                return []
            return [Notice(key=key, order=order, at=at, text=notice.text, cause=notice.cause)]
        if kind == "CHECKPOINT":
            return [Compaction(key=key, order=order, at=at)]
        if kind == "ERROR_MESSAGE":
            error = row.get("error")
            if not isinstance(error, str) or not error:
                return [_unknown(key, order, "ERROR_MESSAGE.error")]
            return [Failure(key=key, order=order, at=at, message=error)]
        return [_unknown(key, order, str(kind))]

    def _generic(
        self,
        file: FileRow,
        text: str,
        stamp: datetime | None,
    ) -> list[AnyEntry]:
        row = file.row
        status = row.get("status")
        key, order = f"agy:{file.offset}", Order(file.offset)
        if status not in ("DONE", "RUNNING", "ERROR", "INVALID"):
            return [_unknown(key, order, "GENERIC.status")]
        call = self._match_call(file)
        error = row.get("error")
        shown = background_notice(text) if status == "RUNNING" else without_stamps(text)
        if status in ("ERROR", "INVALID") and isinstance(error, str) and error not in shown:
            shown = f"{shown}\n{error}".strip()
        completed = stamp_of(completed_at_stamp(text))
        result_at = (
            completed.isoformat()
            if completed is not None and (stamp is None or completed >= stamp)
            else None
        )
        return [
            ToolResult(
                key=key,
                order=order,
                at=result_at,
                call_id=call.id,
                content=shown,
                status=ToolStatus.ERROR if status in ("ERROR", "INVALID") else ToolStatus.OK,
            )
        ]

    def _match_call(self, file: FileRow) -> Call:
        step = _valid_step(file.row.get("step_index"))
        if not self._calls:
            if step is not None and (prior := self._calls_by_step.get(step)) is not None:
                return prior
            # meiva:note
            # The window has not reached the call yet. Keep its output visible while the common
            # window reader looks back for context; a whole record never starts with a result.
            return Call(f"agy:before:{file.offset}")
        if step is not None and self._planner_step is not None:
            offset = step - self._planner_step - 1
            if 0 <= offset < len(self._calls):
                self._used.add(offset)
                self._result += 1
                return self._calls[offset]
            if step < self._planner_step:
                return self._calls_by_step.get(step) or Call(f"agy:before:{file.offset}")
        for idx in range(len(self._calls)):
            if idx not in self._used:
                self._used.add(idx)
                self._result += 1
                return self._calls[idx]
        self._result += 1
        return self._calls[-1]

    def _planner(
        self,
        offset: int,
        row: Mapping[str, object],
        stamp: datetime | None,
        at: str | None,
    ) -> list[AnyEntry]:
        self._calls, self._planner_step, self._used, self._result = (), None, set(), 0
        key = planner_block_key(offset, "content")
        found: list[AnyEntry] = []
        thinking, text = row.get("thinking"), row.get("content")
        if isinstance(thinking, str) and thinking.strip():
            # meiva:note
            # Antigravity's PLANNER_RESPONSE.created_at is the step start; advance Reasoning.at by
            # thinkingDuration when known so committed reasoning items uniformly carry their
            # completion time (`start = created_at - reasoning_ms`, `end = created_at`).
            duration_ms = _reasoning_ms(row)
            reasoning_at = _reasoning_completed_at(stamp, duration_ms)
            block = planner_block_key(offset, "thinking")
            found.append(
                Reasoning(
                    key=block,
                    order=Order(offset),
                    at=reasoning_at,
                    text=thinking.strip(),
                    duration_ms=duration_ms,
                    block=block,
                )
            )
        if isinstance(text, str) and text.strip():
            found.append(
                AgentText(key=key, order=Order(offset, 1), at=at, text=text.strip(), block=key)
            )
        raw = row.get("tool_calls", [])
        if not is_object_list(raw):
            return [*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_calls")]
        calls: list[Call] = []
        for index, call in enumerate(raw):
            if not is_object_dict(call):
                return [*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_call")]
            name, args = call.get("name"), call.get("args")
            if not isinstance(name, str) or not is_object_dict(args):
                return [*found, _unknown(key, Order(offset), "PLANNER_RESPONSE.tool_call")]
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
        self._calls = tuple(calls)
        self._planner_step = planner_step
        self._used = set()
        self._result = 0
        if planner_step is not None:
            for index, item in enumerate(calls):
                self._calls_by_step[planner_step + 1 + index] = item
                if len(self._calls_by_step) > _MAX_STEP_CALL_CACHE:
                    del self._calls_by_step[next(iter(self._calls_by_step))]
        return found


def _reasoning_completed_at(stamp: datetime | None, duration_ms: int | None) -> str | None:
    if stamp is None:
        return None
    return (stamp + timedelta(milliseconds=duration_ms or 0)).isoformat()


def _unknown(key: str, order: Order, detail: str) -> Anomaly:
    return Anomaly(
        key=f"{key}:unknown", order=order, anomaly=AnomalyKind.UNKNOWN_TYPE, detail=detail
    )


def _input_wire(row: Mapping[str, object]) -> str | None:
    key, content = row.get(ROW_KEY), row.get("content")
    if ROW_KEY in row:
        return wire_id(key) if isinstance(key, str) else None
    digest = legacy_marker_digest(content) if isinstance(content, str) else None
    return None if digest is None else f"{_INPUT_WIRE}{digest}"


def input_wire_ids(rows: Sequence[FileRow]) -> dict[str, InputRow]:
    return {
        wire: InputRow(stamp)
        for r in rows
        if r.row.get("type") == "USER_INPUT"
        and (wire := _input_wire(r.row)) is not None
        and (stamp := stamp_of(r.row.get("created_at"))) is not None
    }


def _reasoning_ms(row: Mapping[str, object]) -> int | None:
    value = row.get("meiva_reasoning_ms")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
