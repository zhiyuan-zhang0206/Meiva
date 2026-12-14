from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    LocatorMiss,
    RowRef,
    inspect_claude_append,
    inspect_claude_rows,
    read_claude_record_append,
    read_record_span,
)
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow, jsonl_rows
from base.lm.harness.session.transcript.entries import (
    AgentText,
    ToolCall,
    ToolResult,
    ToolStatus,
    TurnEnd,
)
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    MAX_OWNER_WORK_STEPS,
    OwnerWorkName,
    OwnerWorkStep,
)

from .work_steps import safe_work_name

# meiva:link base/lm/harness/docs/owner-turn.md


class ClaudeOwnerRecordError(RuntimeError): ...


class ClaudeOwnerRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    stop_id: str = Field(min_length=1, max_length=256)
    start: int = Field(default=0, ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES:
            raise ValueError("Claude sealed turn exceeds its record span budget")
        return self


def prove_owner_turn(
    home: Path,
    workspace: Path,
    session: str,
    input_key: str,
    *,
    floor: ClaudeRecordFloor | None = None,
) -> ClaudeOwnerRecord:
    data = read_claude_record_append(
        home, workspace, session, floor=floor, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeOwnerRecordError(f"Claude appended record could not be verified: {data.reason}")
    attempt = InputAttempt(RecordBinding(session, session, 1), input_key, input_key)
    observed = inspect_claude_append(data, attempt)
    stop = observed.seal_row
    if (
        stop is None
        or observed.input_row is None
        or not isinstance(observed.reconciled.output, ConfirmedOutput)
        or observed.input_row.uuid != key_uuid(input_key)
    ):
        raise ClaudeOwnerRecordError(
            "Claude record does not prove this turn's input and closing row"
        )
    start = floor.offset if floor is not None else 0
    return ClaudeOwnerRecord(
        session_id=session,
        turn_id=observed.input_row.uuid,
        stop_id=stop.uuid,
        start=start,
        end=start + stop.end,
        digest=sha256(data[: stop.end]).hexdigest(),
    )


def read_owner_reply(home: Path, workspace: Path, evidence: ClaudeOwnerRecord) -> str:
    rows = _sealed_rows(home, workspace, evidence)
    return _reply_text(rows, evidence, _stop_message(rows[-1], evidence))


def read_claude_input_timestamp(
    home: Path, workspace: Path, evidence: ClaudeOwnerRecord, input_key: str
) -> str | None:
    rows = _sealed_rows(home, workspace, evidence)
    anchor = _sealed_input(rows, evidence, input_key)
    if anchor is None:
        return None
    row = next(row for row in rows if row.offset == anchor.offset)
    raw = row.fields.get("timestamp")
    return raw if isinstance(raw, str) else None


def read_claude_reply_with_work(
    home: Path,
    workspace: Path,
    evidence: ClaudeOwnerRecord,
    input_key: str,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str, tuple[OwnerWorkStep, ...]] | None:
    rows = _sealed_rows(home, workspace, evidence)
    body = public_text(_reply_text(rows, evidence, _stop_message(rows[-1], evidence)))
    if body is None:
        return None
    try:
        return body, _sealed_work_steps(rows, evidence, input_key)
    except (TypeError, ValueError, OverflowError):
        return body, ()


def _sealed_rows(home: Path, workspace: Path, evidence: ClaudeOwnerRecord) -> tuple[RecordRow, ...]:
    read_start = max(0, evidence.start - 1)
    span = read_record_span(
        home,
        workspace,
        evidence.session_id,
        low=read_start,
        end=evidence.end,
        max_bytes=MAX_BLOCK_BYTES + 1,
    )
    if isinstance(span, LocatorMiss) or (evidence.start and span[:1] != b"\n"):
        raise ClaudeOwnerRecordError("Claude reply record no longer matches its sealed span")
    data = span[evidence.start - read_start :]
    if sha256(data).hexdigest() != evidence.digest:
        raise ClaudeOwnerRecordError("Claude reply record no longer matches its sealed span")
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise ClaudeOwnerRecordError("Claude reply record cannot be decoded")
    return rows


def _sealed_work_steps(
    rows: tuple[RecordRow, ...], evidence: ClaudeOwnerRecord, input_key: str
) -> tuple[OwnerWorkStep, ...]:
    anchor = _sealed_input(rows, evidence, input_key)
    return () if anchor is None else _project_work(rows, evidence.session_id, anchor.end)


def _sealed_input(
    rows: tuple[RecordRow, ...], evidence: ClaudeOwnerRecord, input_key: str
) -> RowRef | None:
    if key_uuid(input_key) != evidence.turn_id:
        return None
    binding = RecordBinding(evidence.session_id, evidence.session_id, 1)
    observed = inspect_claude_rows(rows, InputAttempt(binding, input_key, input_key))
    anchor, stop = observed.input_row, observed.seal_row
    if (
        anchor is None
        or anchor.uuid != evidence.turn_id
        or stop is None
        or stop.uuid != evidence.stop_id
        or stop.end != rows[-1].end
        or not isinstance(observed.reconciled.output, ConfirmedOutput)
    ):
        return None
    return anchor


def _project_work(
    rows: Sequence[RecordRow], session: str, input_end: int
) -> tuple[OwnerWorkStep, ...]:
    calls: dict[str, OwnerWorkName] = {}
    results: dict[str, ToolStatus] = {}
    ambiguous: set[str] = set()
    for entry in _root_tool_events(rows, session, input_end):
        if isinstance(entry, ToolCall) and entry.call_id and entry.name:
            if entry.call_id in calls:
                ambiguous.add(entry.call_id)
            elif len(calls) < MAX_OWNER_WORK_STEPS:
                calls[entry.call_id] = safe_work_name(entry.name)
        elif isinstance(entry, ToolResult) and entry.call_id in calls:
            if entry.call_id in results:
                ambiguous.add(entry.call_id)
            results[entry.call_id] = entry.status
    return _settled_steps(calls, results, ambiguous)


def _settled_steps(
    calls: Mapping[str, OwnerWorkName], results: Mapping[str, ToolStatus], ambiguous: set[str]
) -> tuple[OwnerWorkStep, ...]:
    settled: list[tuple[OwnerWorkName, ToolStatus]] = [
        (name, status)
        for call, name in calls.items()
        if call not in ambiguous
        and (status := results.get(call)) is not None
        and status is not ToolStatus.BACKGROUND
    ]
    return tuple(
        OwnerWorkStep(
            id=str(index), name=name, status="completed" if status is ToolStatus.OK else "failed"
        )
        for index, (name, status) in enumerate(settled, 1)
    )


def _root_tool_events(
    rows: Sequence[RecordRow], session: str, input_end: int
) -> Iterator[ToolCall | ToolResult]:
    for row in rows:
        fields = row.fields
        if (
            row.offset < input_end
            or fields.get("sessionId") != session
            or fields.get("isSidechain") is not False
            or fields.get("type") not in ("assistant", "user")
        ):
            continue
        _, entries = parse_row(ParseState(), fields, line=row.offset)
        for entry in entries:
            if isinstance(entry, ToolCall | ToolResult):
                yield entry


def _stop_message(stop: RecordRow, evidence: ClaudeOwnerRecord) -> str:
    message = stop.fields.get("message")
    _, entries = parse_row(ParseState(), stop.fields, line=stop.offset)
    if (
        stop.fields.get("uuid") != evidence.stop_id
        or stop.fields.get("sessionId") != evidence.session_id
        or not is_object_dict(message)
        or not isinstance(message_id := message.get("id"), str)
        or not any(isinstance(entry, TurnEnd) for entry in entries)
    ):
        raise ClaudeOwnerRecordError("Claude reply record has an unexpected closing row")
    return message_id


def _reply_text(rows: Sequence[RecordRow], evidence: ClaudeOwnerRecord, message_id: str) -> str:
    texts: list[str] = []
    seen_input = False
    for row in rows:
        fields = row.fields
        if fields.get("uuid") == evidence.turn_id:
            seen_input = (
                fields.get("type") == "user" and fields.get("sessionId") == evidence.session_id
            )
        if seen_input and _reply_row(fields, evidence.session_id, message_id):
            _, entries = parse_row(ParseState(), fields, line=row.offset)
            texts.extend(
                entry.text for entry in entries if isinstance(entry, AgentText) and entry.complete
            )
    if not seen_input:
        raise ClaudeOwnerRecordError("Claude reply record has no matching input")
    return "\n".join(texts)


def _reply_row(fields: Mapping[str, object], session_id: str, message_id: str) -> bool:
    candidate = fields.get("message")
    return (
        fields.get("sessionId") == session_id
        and fields.get("isSidechain") is False
        and is_object_dict(candidate)
        and candidate.get("id") == message_id
    )
