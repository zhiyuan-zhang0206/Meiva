from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import ProviderRecordProjection
from base.lm.harness.antigravity import sealed_command_completions
from base.lm.harness.antigravity.transcript.input_store import (
    Ledger,
    SentInput,
    answers,
    input_row_digest,
    inputs_path,
    load_ledger,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import RecordRow, file_signature, jsonl_rows
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerWorkName,
    OwnerWorkStep,
)

from .work_steps import safe_work_name

# meiva:link base/lm/harness/docs/owner-turn.md


class AgyOwnerRecordError(RuntimeError): ...


type AgyTerminalReason = Literal[
    "end_turn", "refusal", "max_tokens", "max_turn_requests", "permission_denied"
]


class AgyOwnerRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1, 2] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^agy:[0-9]{1,19}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    planner_offsets: tuple[int, ...] = Field(default=(), max_length=512)
    stop_reason: AgyTerminalReason | None = None

    @property
    def provider_status(self) -> Literal["refused", "permission_denied", "limit_reached"] | None:
        match self.stop_reason:
            case "refusal":
                return "refused"
            case "permission_denied":
                return "permission_denied"
            case "max_tokens" | "max_turn_requests":
                return "limit_reached"
            case _:
                return None

    @model_validator(mode="after")
    def check_span(self) -> Self:
        offset = int(self.turn_id.removeprefix("agy:"))
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES or not self.start < offset < self.end:
            raise ValueError("Antigravity reply is outside its sealed record span")
        if self.version == 1:
            if self.planner_offsets or self.stop_reason is not None:
                raise ValueError("Legacy Antigravity evidence has unexpected terminal data")
        elif (
            self.stop_reason is None
            or not self.planner_offsets
            or tuple(sorted(set(self.planner_offsets))) != self.planner_offsets
            or self.planner_offsets[0] <= self.start
            or self.planner_offsets[-1] != offset
        ):
            raise ValueError("Antigravity evidence has an invalid planner projection")
        return self


def agy_owner_record_path(home: Path, session_id: str) -> Path:
    path = transcript_path(session_id, home=home)
    if path is None or path.resolve(strict=True) != path:
        raise AgyOwnerRecordError("Antigravity record is missing from its canonical provider path")
    return path


def read_agy_record_span(
    path: Path,
    start: int,
    end: int,
    *,
    include_last: bool = False,
    file_id: tuple[int, int] | None = None,
) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        if file_id is not None and file_id != (opened.st_dev, opened.st_ino):
            raise AgyOwnerRecordError("Antigravity record changed after live attribution")
        span_size = end - start
        if not S_ISREG(opened.st_mode) or not 0 < span_size <= MAX_BLOCK_BYTES:
            raise AgyOwnerRecordError("Antigravity record span is unreadable or exceeds its budget")
        if start:
            _ = stream.seek(start - 1)
            if stream.read(1) != b"\n":
                raise AgyOwnerRecordError("Antigravity record span starts inside a row")
        data = stream.read(span_size)
        if len(data) != span_size:
            raise AgyOwnerRecordError("Antigravity record ended before its projected row")
        if include_last:
            data += stream.readline(MAX_BLOCK_BYTES - span_size + 1)
        if len(data) > MAX_BLOCK_BYTES or file_signature(opened) != file_signature(os.fstat(fd)):
            raise AgyOwnerRecordError("Antigravity record changed while reading")
        return data


def _single_turn(data: bytes) -> tuple[RecordRow, RecordRow]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or len(rows) != 2:
        raise AgyOwnerRecordError("Antigravity requires one native input and one planner row")
    return rows[0], rows[1]


def _body(prompt: RecordRow, reply: RecordRow) -> str:
    first, last = prompt.fields, reply.fields
    if (first.get("type"), first.get("source"), first.get("status")) != (
        "USER_INPUT",
        "USER_EXPLICIT",
        "DONE",
    ):
        raise AgyOwnerRecordError("Antigravity input is not a completed user record")
    if (last.get("type"), last.get("source"), last.get("status")) != (
        "PLANNER_RESPONSE",
        "MODEL",
        "DONE",
    ) or last.get("tool_calls"):
        raise AgyOwnerRecordError("Antigravity planner row is not a completed plain reply")
    position = first.get("step_index")
    text = last.get("content")
    if type(position) is not int or type(last.get("step_index")) is not int:
        raise AgyOwnerRecordError("Antigravity record has no native step numbering")
    if last["step_index"] != position + 1 or not isinstance(text, str) or not text.strip():
        raise AgyOwnerRecordError("Antigravity planner row does not close the input")
    return text.strip()


def _ledger(path: Path) -> Ledger:
    ledger_path = inputs_path(path)
    if (
        ledger_path.resolve(strict=True) != ledger_path
        or ledger_path.stat().st_size > MAX_BLOCK_BYTES
    ):
        raise AgyOwnerRecordError("Antigravity input journal is not locally verifiable")
    return load_ledger(ledger_path, max_bytes=MAX_BLOCK_BYTES)


def _sent(ledger: Ledger, input_key: str) -> SentInput:
    matches = [entry for entry in ledger.sent if entry.key == input_key]
    if len(matches) != 1 or input_key in ledger.dropped:
        raise AgyOwnerRecordError("Antigravity has no unique current input journal entry")
    return matches[0]


def prove_agy_owner_turn(
    home: Path,
    session_id: str,
    input_key: str,
    witness: ProviderRecordProjection,
    stop_reason: AgyTerminalReason,
) -> AgyOwnerRecord:
    path = agy_owner_record_path(home, session_id)
    sent = _sent(_ledger(path), input_key)
    start, input_digest = witness.input_row
    offsets = tuple(offset for offset, _digest in witness.planner_rows)
    if witness.input_key != input_key or start < sent.min_offset or not offsets:
        raise AgyOwnerRecordError("Antigravity record does not match the attributed ACP turn")
    span = read_agy_record_span(
        path, start, offsets[-1], include_last=True, file_id=witness.file_id
    )
    _, prompt, planners = _projection_rows(span, start, offsets)
    if not answers(prompt.fields, sent) or input_row_digest(prompt.fields) != input_digest:
        raise AgyOwnerRecordError("Antigravity record does not match the attributed ACP input")
    if tuple(input_row_digest(row.fields) for row in planners) != tuple(
        digest for _offset, digest in witness.planner_rows
    ):
        raise AgyOwnerRecordError("Antigravity record does not match the completed ACP projection")
    return AgyOwnerRecord(
        version=2,
        session_id=session_id,
        turn_id=f"agy:{offsets[-1]}",
        start=start,
        end=start + len(span),
        digest=sha256(span).hexdigest(),
        planner_offsets=offsets,
        stop_reason=stop_reason,
    )


def _projection_rows(
    data: bytes, start: int, offsets: Sequence[int]
) -> tuple[tuple[RecordRow, ...], RecordRow, tuple[RecordRow, ...]]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise AgyOwnerRecordError("Antigravity record projection is unreadable or unsealed")
    native = {start + row.offset: row for row in rows}
    if tuple(sorted(set(offsets))) != tuple(offsets) or any(
        offset not in native for offset in offsets
    ):
        raise AgyOwnerRecordError("Antigravity projection does not name complete native rows")
    selected = tuple(native[offset] for offset in offsets)
    prompt = rows[0]
    if not selected or selected[-1] is not rows[-1] or not _foreground_rows(rows, selected):
        raise AgyOwnerRecordError("Antigravity projection does not seal one attributed input")
    return rows, prompt, selected


def _foreground_rows(rows: Sequence[RecordRow], planners: Sequence[RecordRow]) -> bool:
    return (
        agy_row_role(rows[0]) == ("USER_INPUT", "USER_EXPLICIT", "DONE")
        and not any(row.fields.get("type") == "USER_INPUT" for row in rows[1:])
        and all(agy_row_role(row) == ("PLANNER_RESPONSE", "MODEL", "DONE") for row in planners)
    )


def agy_row_role(row: RecordRow) -> tuple[object, object, object]:
    return row.fields.get("type"), row.fields.get("source"), row.fields.get("status")


def read_agy_owner_reply(home: Path, evidence: AgyOwnerRecord) -> str:
    return "\n".join(read_agy_reply_blocks(home, evidence))


def read_agy_reply_blocks(home: Path, evidence: AgyOwnerRecord) -> tuple[str, ...]:
    path = agy_owner_record_path(home, evidence.session_id)
    span = _sealed_span(path, evidence)
    if evidence.version == 2:
        _, _, planners = _projection_rows(span, evidence.start, evidence.planner_offsets)
        return _planner_blocks(planners)
    prompt, reply = _single_turn(span)
    if evidence.turn_id != f"agy:{evidence.start + reply.offset}":
        raise AgyOwnerRecordError("Antigravity reply record names a different planner row")
    return (_body(prompt, reply),)


def read_agy_input_timestamp(home: Path, evidence: AgyOwnerRecord, input_key: str) -> str | None:
    if evidence.version != 2:
        return None
    path = agy_owner_record_path(home, evidence.session_id)
    _, prompt, _ = _projection_rows(
        _sealed_span(path, evidence), evidence.start, evidence.planner_offsets
    )
    raw = prompt.fields.get("created_at")
    if not isinstance(raw, str) or not _has_current_bound_input(
        path, evidence.start, prompt, input_key
    ):
        return None
    return raw


def read_agy_reply_with_work(
    home: Path,
    evidence: AgyOwnerRecord,
    input_key: str,
    *,
    project_reply: Callable[[tuple[str, ...]], str | None],
) -> tuple[str, tuple[OwnerWorkStep, ...]] | None:
    if evidence.version != 2:
        return None
    path = agy_owner_record_path(home, evidence.session_id)
    rows, prompt, planners = _projection_rows(
        _sealed_span(path, evidence), evidence.start, evidence.planner_offsets
    )
    if (body := project_reply(_planner_blocks(planners))) is None:
        return None
    if not _has_current_bound_input(path, evidence.start, prompt, input_key):
        return body, ()
    return body, _project_work(rows, frozenset(row.offset for row in planners), evidence.session_id)


def _sealed_span(path: Path, evidence: AgyOwnerRecord) -> bytes:
    span = read_agy_record_span(path, evidence.start, evidence.end)
    if sha256(span).hexdigest() != evidence.digest:
        raise AgyOwnerRecordError("Antigravity reply record no longer matches its sealed span")
    return span


def _planner_blocks(planners: Sequence[RecordRow]) -> tuple[str, ...]:
    return tuple(
        text.strip()
        for row in planners
        if isinstance(text := row.fields.get("content"), str) and text.strip()
    )


def _has_current_bound_input(path: Path, start: int, prompt: RecordRow, key: str) -> bool:
    try:
        ledger = _ledger(path)
        sent = _sent(ledger, key)
    except (OSError, ValueError, AgyOwnerRecordError):
        return False
    refs = [bound for bound in ledger.bound_entries() if bound.key == key]
    return (
        len(refs) == 1
        and refs[0].offset == start
        and ledger.bound.get(start) == key
        and refs[0].row_digest == input_row_digest(prompt.fields)
        and key not in ledger.unproven_keys()
        and sent.min_offset <= start
        and answers(prompt.fields, sent)
    )


@dataclass(slots=True)
class _Work:
    name: OwnerWorkName
    status: Literal["completed", "failed"] | None = None
    ambiguous: bool = False
    notice_status: Literal["completed", "failed"] | None = None

    def settled(self) -> Literal["completed", "failed"] | None:
        if self.ambiguous or (
            self.status is not None and self.notice_status not in (None, self.status)
        ):
            return None
        return self.status or self.notice_status


def _project_work(
    rows: Sequence[RecordRow], attributed_planners: frozenset[int], session_id: str
) -> tuple[OwnerWorkStep, ...]:
    steps: list[_Work] = []
    current: dict[int, _Work] = {}
    seen: dict[int, _Work] = {}
    for row in rows:
        role, source, status = agy_row_role(row)
        if role == "PLANNER_RESPONSE":
            current = _planner_tools(row) if row.offset in attributed_planners else {}
            _mark_repeated_slots(current, seen)
            steps.extend(current.values())
        elif role == "GENERIC" and source == "MODEL" and status in ("DONE", "ERROR", "INVALID"):
            step = row.fields.get("step_index")
            if type(step) is int and (matched := current.get(step)) is not None:
                matched.ambiguous |= matched.status is not None
                matched.status = "completed" if status == "DONE" else "failed"
    _apply_command_outcomes(rows, attributed_planners, session_id, seen)
    return _settled_work(steps)


def _apply_command_outcomes(
    rows: Sequence[RecordRow],
    attributed_planners: frozenset[int],
    session_id: str,
    seen: dict[int, _Work],
) -> None:
    outcomes = sealed_command_completions(
        [row.fields for row in rows],
        {index for index, row in enumerate(rows) if row.offset in attributed_planners},
        session_id,
    )
    for step, succeeded in outcomes.items():
        if (work := seen.get(step)) is not None:
            work.notice_status = "completed" if succeeded else "failed"


def _mark_repeated_slots(current: dict[int, _Work], seen: dict[int, _Work]) -> None:
    for position in current.keys() & seen.keys():
        seen[position].ambiguous = current[position].ambiguous = True
    seen.update(current)


def _settled_work(steps: Sequence[_Work]) -> tuple[OwnerWorkStep, ...]:
    settled: list[tuple[OwnerWorkName, Literal["completed", "failed"]]] = [
        (step.name, status) for step in steps if (status := step.settled()) is not None
    ]
    return tuple(
        OwnerWorkStep(id=str(index), name=name, status=status)
        for index, (name, status) in enumerate(settled, 1)
    )


def _planner_tools(row: RecordRow) -> dict[int, _Work]:
    step, calls = row.fields.get("step_index"), row.fields.get("tool_calls")
    if type(step) is not int or step < 0 or not is_object_list(calls):
        return {}
    return {
        step + ordinal: _Work(safe_work_name(name))
        for ordinal, call in enumerate(calls, 1)
        if is_object_dict(call) and isinstance(name := call.get("name"), str) and name
    }
