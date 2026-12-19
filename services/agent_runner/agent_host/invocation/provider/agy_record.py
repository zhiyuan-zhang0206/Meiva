from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from operator import not_
from pathlib import Path
from stat import S_ISREG
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.timeline_item import TimelineItem
from base.lm.harness import ProviderRecordProjection, TurnOrigin
from base.lm.harness.antigravity import sealed_command_completions
from base.lm.harness.antigravity.transcript import AgyLedgerTurn, agy_ledger
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    Ledger,
    SentInput,
    answers,
    bind_inputs,
    input_ledger_signature,
    input_row_digest,
    inputs_path,
    load_ledger,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import RecordRow, file_signature, jsonl_rows
from base.lm.harness.session.transcript.projection import TurnLedger
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    normalized_stamp,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostProviderStatus,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projected_turn_status,
    projection_gap,
)

from .work_record import project_work_record

# meiva:link base/lm/harness/docs/host-turn.md


class AgyHostRecordError(RuntimeError): ...


type AgyTerminalReason = Literal[
    "end_turn", "refusal", "max_tokens", "max_turn_requests", "permission_denied"
]

# The turn id prefix a result of Antigravity's own turn carries.
AGY_BACKGROUND_TURN = "agy-background:"


def agy_provider_status(stop_reason: AgyTerminalReason | None) -> HostProviderStatus | None:
    match stop_reason:
        case "refusal":
            return "refused"
        case "permission_denied":
            return "permission_denied"
        case "max_tokens" | "max_turn_requests":
            return "limit_reached"
        case _:
            return None


class AgyHostRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1, 2, 3] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^agy:[0-9]{1,19}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    planner_offsets: tuple[int, ...] = Field(default=(), max_length=512)
    stop_reason: AgyTerminalReason | None = None
    steered_offsets: tuple[int, ...] = Field(default=(), max_length=511, exclude_if=not_)

    @property
    def provider_status(self) -> HostProviderStatus | None:
        return agy_provider_status(self.stop_reason)

    @model_validator(mode="after")
    def check_span(self) -> Self:
        offset = int(self.turn_id.removeprefix("agy:"))
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES or not self.start < offset < self.end:
            raise ValueError("Antigravity reply is outside its sealed record span")
        if not self._valid_steering_offsets(offset):
            raise ValueError("Antigravity has an invalid steering projection")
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

    def _valid_steering_offsets(self, stop: int) -> bool:
        offsets = self.steered_offsets
        if not offsets:
            return self.version != 3
        return (
            self.version == 3
            and offsets == tuple(sorted(set(offsets)))
            and (self.start < offsets[0] <= offsets[-1] < stop)
        )


def agy_host_record_path(home: Path, session_id: str) -> Path:
    path = transcript_path(session_id, home=home)
    if path is None or path.resolve(strict=True) != path:
        raise AgyHostRecordError("Antigravity record is missing from its canonical provider path")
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
            raise AgyHostRecordError("Antigravity record changed after live attribution")
        span_size = end - start
        if not S_ISREG(opened.st_mode) or not 0 < span_size <= MAX_BLOCK_BYTES:
            raise AgyHostRecordError("Antigravity record span is unreadable or exceeds its budget")
        if start:
            _ = stream.seek(start - 1)
            if stream.read(1) != b"\n":
                raise AgyHostRecordError("Antigravity record span starts inside a row")
        data = stream.read(span_size)
        if len(data) != span_size:
            raise AgyHostRecordError("Antigravity record ended before its projected row")
        if include_last:
            data += stream.readline(MAX_BLOCK_BYTES - span_size + 1)
        if len(data) > MAX_BLOCK_BYTES or file_signature(opened) != file_signature(os.fstat(fd)):
            raise AgyHostRecordError("Antigravity record changed while reading")
        return data


def _single_turn(data: bytes) -> tuple[RecordRow, RecordRow]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or len(rows) != 2:
        raise AgyHostRecordError("Antigravity requires one provider input and one planner row")
    return rows[0], rows[1]


def _body(prompt: RecordRow, reply: RecordRow) -> str:
    first, last = prompt.fields, reply.fields
    if (first.get("type"), first.get("source"), first.get("status")) != (
        "USER_INPUT",
        "USER_EXPLICIT",
        "DONE",
    ):
        raise AgyHostRecordError("Antigravity input is not a completed user record")
    if (last.get("type"), last.get("source"), last.get("status")) != (
        "PLANNER_RESPONSE",
        "MODEL",
        "DONE",
    ) or last.get("tool_calls"):
        raise AgyHostRecordError("Antigravity planner row is not a completed plain reply")
    position = first.get("step_index")
    text = last.get("content")
    if type(position) is not int or type(last.get("step_index")) is not int:
        raise AgyHostRecordError("Antigravity record has no provider step numbering")
    if last["step_index"] != position + 1 or not isinstance(text, str) or not text.strip():
        raise AgyHostRecordError("Antigravity planner row does not close the input")
    return text.strip()


def agy_input_ledger(path: Path) -> Ledger:
    ledger_path = inputs_path(path)
    if (
        ledger_path.resolve(strict=True) != ledger_path
        or ledger_path.stat().st_size > MAX_BLOCK_BYTES
    ):
        raise AgyHostRecordError("Antigravity input journal is not locally verifiable")
    return load_ledger(ledger_path, max_bytes=MAX_BLOCK_BYTES)


def agy_sent_input(ledger: Ledger, input_key: str) -> SentInput:
    matches = [entry for entry in ledger.sent if entry.key == input_key]
    if len(matches) != 1 or input_key in ledger.dropped:
        raise AgyHostRecordError("Antigravity has no unique current input journal entry")
    return matches[0]


def prove_agy_host_turn(
    home: Path,
    session_id: str,
    input_key: str,
    witness: ProviderRecordProjection,
    stop_reason: AgyTerminalReason,
    *,
    input_keys: tuple[str, ...] = (),
) -> AgyHostRecord:
    path = agy_host_record_path(home, session_id)
    ledger = agy_input_ledger(path)
    sent = agy_sent_input(ledger, input_key)
    start, input_digest = witness.input_row
    offsets = tuple(offset for offset, _digest in witness.planner_rows)
    if witness.input_key != input_key or start < sent.min_offset or not offsets:
        raise AgyHostRecordError("Antigravity record does not match the attributed ACP turn")
    span = read_agy_record_span(
        path, start, offsets[-1], include_last=True, file_id=witness.file_id
    )
    keys = (input_key, *(key for key, _, _ in witness.steered_rows))
    if keys != (input_keys or (input_key,)):
        raise AgyHostRecordError("Antigravity projection does not name the acknowledged inputs")
    steered = tuple(offset for _, offset, _ in witness.steered_rows)
    rows, prompt, planners = _projection_rows(span, start, offsets, steered)
    _verify_steered_rows(rows, start, ledger, witness)
    if not answers(prompt.fields, sent) or input_row_digest(prompt.fields) != input_digest:
        raise AgyHostRecordError("Antigravity record does not match the attributed ACP input")
    if not _matches_planner_digests(planners, witness):
        raise AgyHostRecordError("Antigravity record does not match the completed ACP projection")
    return AgyHostRecord(
        version=3 if steered else 2,
        steered_offsets=steered,
        session_id=session_id,
        turn_id=f"agy:{offsets[-1]}",
        start=start,
        end=start + len(span),
        digest=sha256(span).hexdigest(),
        planner_offsets=offsets,
        stop_reason=stop_reason,
    )


def _matches_planner_digests(
    planners: Sequence[RecordRow], witness: ProviderRecordProjection
) -> bool:
    return tuple(input_row_digest(row.fields) for row in planners) == tuple(
        digest for _offset, digest in witness.planner_rows
    )


def _steered_bound_ok(ledger: Ledger, key: str, offset: int, digest: str, *, bound: bool) -> bool:
    if not bound:
        return True
    entry = next(
        (item for item in ledger.bound_entries() if item.key == key and item.offset == offset),
        None,
    )
    return (
        entry is not None
        and ledger.bound.get(offset) == key
        and (entry.row_digest is None or entry.row_digest == digest)
    )


def _verify_steered_rows(
    rows: Sequence[RecordRow],
    start: int,
    ledger: Ledger,
    witness: ProviderRecordProjection,
    *,
    bound: bool = False,
) -> None:
    rows_by_offset = {start + row.offset: row for row in rows}
    for key, offset, digest in witness.steered_rows:
        entry = agy_sent_input(ledger, key)
        row = rows_by_offset[offset]
        valid = (
            offset >= entry.min_offset
            and answers(row.fields, entry)
            and input_row_digest(row.fields) == digest
            and _steered_bound_ok(ledger, key, offset, digest, bound=bound)
        )
        if not valid:
            raise AgyHostRecordError("Antigravity steered input does not match its journal")


def _projection_rows(
    data: bytes, start: int, offsets: Sequence[int], steered: Sequence[int] = ()
) -> tuple[tuple[RecordRow, ...], RecordRow, tuple[RecordRow, ...]]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise AgyHostRecordError("Antigravity record projection is unreadable or unsealed")
    rows_by_offset = {start + row.offset: row for row in rows}
    if tuple(sorted(set(offsets))) != tuple(offsets) or any(
        offset not in rows_by_offset for offset in offsets
    ):
        raise AgyHostRecordError("Antigravity projection does not name complete provider rows")
    selected = tuple(rows_by_offset[offset] for offset in offsets)
    prompt = rows[0]
    if (
        not selected
        or selected[-1] is not rows[-1]
        or not _foreground_rows(rows, selected, start, steered)
    ):
        raise AgyHostRecordError("Antigravity projection does not seal one attributed input")
    return rows, prompt, selected


def _foreground_rows(
    rows: Sequence[RecordRow], planners: Sequence[RecordRow], start: int, steered: Sequence[int]
) -> bool:
    return (
        agy_row_role(rows[0]) == ("USER_INPUT", "USER_EXPLICIT", "DONE")
        and tuple(start + row.offset for row in rows[1:] if row.fields.get("type") == "USER_INPUT")
        == tuple(steered)
        and all(
            agy_row_role(row) == ("USER_INPUT", "USER_EXPLICIT", "DONE")
            for row in rows[1:]
            if start + row.offset in steered
        )
        and all(agy_row_role(row) == ("PLANNER_RESPONSE", "MODEL", "DONE") for row in planners)
    )


def agy_row_role(row: RecordRow) -> tuple[object, object, object]:
    return row.fields.get("type"), row.fields.get("source"), row.fields.get("status")


def read_agy_host_reply(home: Path, evidence: AgyHostRecord) -> str:
    return "\n".join(read_agy_reply_blocks(home, evidence))


def read_agy_sealed_planners(home: Path, evidence: AgyHostRecord) -> tuple[RecordRow, ...]:
    path = agy_host_record_path(home, evidence.session_id)
    span = _sealed_span(path, evidence)
    if evidence.version in (2, 3):
        _, _, planners = _projection_rows(
            span, evidence.start, evidence.planner_offsets, evidence.steered_offsets
        )
        return planners
    _, reply = _single_turn(span)
    if evidence.turn_id != f"agy:{evidence.start + reply.offset}":
        raise AgyHostRecordError("Antigravity reply record names a different planner row")
    return (reply,)


def read_agy_reply_blocks(home: Path, evidence: AgyHostRecord) -> tuple[str, ...]:
    path = agy_host_record_path(home, evidence.session_id)
    span = _sealed_span(path, evidence)
    if evidence.version in (2, 3):
        _, _, planners = _projection_rows(
            span, evidence.start, evidence.planner_offsets, evidence.steered_offsets
        )
        return _planner_blocks(planners)
    prompt, reply = _single_turn(span)
    if evidence.turn_id != f"agy:{evidence.start + reply.offset}":
        raise AgyHostRecordError("Antigravity reply record names a different planner row")
    return (_body(prompt, reply),)


def read_agy_input_timestamp(home: Path, evidence: AgyHostRecord, input_key: str) -> str | None:
    if evidence.version not in (2, 3):
        return None
    path = agy_host_record_path(home, evidence.session_id)
    rows, _, _ = _projection_rows(
        _sealed_span(path, evidence),
        evidence.start,
        evidence.planner_offsets,
        evidence.steered_offsets,
    )
    offsets = (evidence.start, *evidence.steered_offsets)
    for row in rows:
        if evidence.start + row.offset in offsets and has_agy_current_bound_input(
            path, evidence.start + row.offset, row, input_key
        ):
            raw = row.fields.get("created_at")
            return raw if isinstance(raw, str) else None
    return None


def read_agy_reply_with_work(
    home: Path,
    evidence: AgyHostRecord,
    input_key: str,
    *,
    project_reply: Callable[[tuple[str, ...]], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    if evidence.version not in (2, 3):
        return None
    path = agy_host_record_path(home, evidence.session_id)
    rows, prompt, planners = _projection_rows(
        _sealed_span(path, evidence),
        evidence.start,
        evidence.planner_offsets,
        evidence.steered_offsets,
    )
    if not has_agy_current_bound_input(path, evidence.start, prompt, input_key):
        return None
    attributed = frozenset(row.offset for row in planners)
    bound = replace(prompt, fields={**prompt.fields, ROW_KEY: input_key})
    selected = (bound, *_sealed_work_rows(rows, attributed, evidence.session_id))
    return project_reply(_planner_blocks(planners)), project_work_record(
        "antigravity", input_key, selected, offset=evidence.start, settled_tools_only=True
    )


def _sealed_work_rows(
    rows: Sequence[RecordRow], attributed: frozenset[int], session_id: str
) -> tuple[RecordRow, ...]:
    outcomes = sealed_command_completions(
        [row.fields for row in rows],
        {index for index, row in enumerate(rows) if row.offset in attributed},
        session_id,
    )
    terminal_steps, notice_status = _sealed_result_status(rows, outcomes)
    selected: list[RecordRow] = []
    planner_attributed = False
    for index, row in enumerate(rows[1:], start=1):
        role, source, status = agy_row_role(row)
        if role == "PLANNER_RESPONSE":
            planner_attributed = row.offset in attributed
            if planner_attributed:
                selected.append(row)
        elif role == "GENERIC" and planner_attributed and source == "MODEL":
            result = _sealed_tool_result(
                row, status, outcomes.get(index), terminal_steps, notice_status
            )
            if result is not None:
                selected.append(result)
    return tuple(selected)


def _sealed_result_status(
    rows: Sequence[RecordRow], outcomes: Mapping[int, tuple[bool, str]]
) -> tuple[Counter[int], dict[int, str]]:
    terminal_steps = Counter(
        step
        for row in rows
        if agy_row_role(row)[1:] in {("MODEL", "DONE"), ("MODEL", "ERROR"), ("MODEL", "INVALID")}
        and row.fields.get("type") == "GENERIC"
        and type(step := row.fields.get("step_index")) is int
    )
    notice_status = {
        step: "DONE" if succeeded else "ERROR"
        for index, (succeeded, _) in outcomes.items()
        if type(step := rows[index].fields.get("step_index")) is int
    }
    return terminal_steps, notice_status


def _sealed_tool_result(
    row: RecordRow,
    status: object,
    outcome: tuple[bool, str] | None,
    terminal_steps: Counter[int],
    notice_status: Mapping[int, str],
) -> RecordRow | None:
    step = row.fields.get("step_index")
    if type(step) is not int:
        return None
    if outcome is not None and terminal_steps[step] == 0:
        succeeded, result = outcome
        return replace(
            row,
            fields={**row.fields, "status": "DONE" if succeeded else "ERROR", "content": result},
        )
    return row if _terminal_work_row(status, step, terminal_steps, notice_status) else None


def _terminal_work_row(
    status: object, step: object, counts: Counter[int], notices: Mapping[int, str]
) -> bool:
    if status not in ("DONE", "ERROR", "INVALID") or type(step) is not int or counts[step] != 1:
        return False
    return notices.get(step) in (None, "DONE" if status == "DONE" else "ERROR")


def _sealed_span(path: Path, evidence: AgyHostRecord) -> bytes:
    span = read_agy_record_span(path, evidence.start, evidence.end)
    if sha256(span).hexdigest() != evidence.digest:
        raise AgyHostRecordError("Antigravity reply record no longer matches its sealed span")
    return span


def _planner_blocks(planners: Sequence[RecordRow]) -> tuple[str, ...]:
    return tuple(
        text.strip()
        for row in planners
        if isinstance(text := row.fields.get("content"), str) and text.strip()
    )


def has_agy_current_bound_input(path: Path, start: int, prompt: RecordRow, key: str) -> bool:
    try:
        ledger = agy_input_ledger(path)
        sent = agy_sent_input(ledger, key)
    except (OSError, ValueError, AgyHostRecordError):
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


@dataclass(frozen=True, slots=True)
class AgyRecordAnalysis:
    path: Path
    rows: tuple[FileRow, ...]
    session_id: str
    ledger: TurnLedger
    turns: tuple[AgyLedgerTurn, ...]
    provider_statuses: Mapping[str, HostProviderStatus | None]


def _record_stop_reason(row: Mapping[str, object]) -> AgyTerminalReason | None:
    raw = next((row[k] for k in ("stop_reason", "stopReason", "finish_reason") if k in row), None)
    if raw is None:
        return None
    if raw in ("end_turn", "refusal", "max_tokens", "max_turn_requests", "permission_denied"):
        return raw
    raise AgyHostRecordError("Antigravity record has an invalid stop reason")


def _provider_turn_id(turn: AgyLedgerTurn) -> str:
    prefix = AGY_BACKGROUND_TURN if turn.turn.origin is TurnOrigin.HARNESS else "agy:"
    return f"{prefix}{turn.start}"


def analyze_agy_record(
    home: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None = None,
) -> AgyRecordAnalysis | None:
    path = transcript_path(session_id, home=home)
    if path is None or not path.is_file():
        return None
    if path.resolve(strict=True) != path:
        raise AgyHostRecordError("Antigravity record is not at its canonical provider path")
    raw_rows = RecordFile(path).rows_after(0).rows
    bound, _fresh = bind_inputs(path, raw_rows)
    rows = tuple(
        FileRow(row.offset, row.end, fields) for row, fields in zip(raw_rows, bound, strict=True)
    )
    ledger_turns = agy_ledger(rows, input_keys)
    by_offset = {row.offset: row for row in rows}
    statuses: dict[str, HostProviderStatus | None] = {}
    for item in ledger_turns:
        turn_id = _provider_turn_id(item)
        planner = by_offset.get(item.planner_offsets[-1]) if item.planner_offsets else None
        reason = None if planner is None else _record_stop_reason(planner.row)
        if live_stop_reasons is not None and turn_id in live_stop_reasons:
            reason = live_stop_reasons[turn_id]
        statuses[turn_id] = agy_provider_status(reason)
    ledger = TurnLedger(tuple(item.turn for item in ledger_turns))
    return AgyRecordAnalysis(path, rows, session_id, ledger, ledger_turns, statuses)


def agy_record_signature(home: Path, session_id: str) -> tuple[int, ...] | None:
    path = transcript_path(session_id, home=home)
    if path is None or not path.is_file():
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    signature = input_ledger_signature(inputs_path(path))
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, *signature


def agy_turn_for_identity(analysis: AgyRecordAnalysis, turn_id: str) -> AgyLedgerTurn:
    found = next((turn for turn in analysis.turns if _provider_turn_id(turn) == turn_id), None)
    if found is not None:
        return found
    raise AgyHostRecordError("Antigravity record has no such turn")


def _agy_span(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn
) -> tuple[tuple[RecordRow, ...], tuple[RecordRow, ...], tuple[RecordRow, ...]]:
    rows = tuple(
        RecordRow(row.offset, row.end, row.row)
        for row in analysis.rows
        if turn.start <= row.offset < turn.end
    )
    if not rows or not all(
        (
            rows[-1].offset == turn.planner_offsets[-1],
            0 < turn.end - turn.start <= MAX_BLOCK_BYTES,
            tuple(sorted(set(turn.planner_offsets))) == turn.planner_offsets,
            tuple(sorted(set(turn.steered_offsets))) == turn.steered_offsets,
        )
    ):
        raise AgyHostRecordError("Antigravity turn record span is incomplete or invalid")
    relative = tuple(
        RecordRow(row.offset - turn.start, row.end - turn.start, row.fields) for row in rows
    )
    planners = tuple(
        next(row for row in relative if row.offset == offset - turn.start)
        for offset in turn.planner_offsets
    )
    seen = tuple(
        row.offset + turn.start for row in relative if row.fields.get("type") == "PLANNER_RESPONSE"
    )
    if not all(
        (
            seen == turn.planner_offsets,
            _foreground_rows(relative, planners, turn.start, turn.steered_offsets),
        )
    ):
        raise AgyHostRecordError("Antigravity turn does not name a complete foreground turn")
    return rows, relative, planners


def _agy_journal_valid(
    analysis: AgyRecordAnalysis,
    turn: AgyLedgerTurn,
    rows: Sequence[RecordRow],
    relative: Sequence[RecordRow],
) -> None:
    ledger = agy_input_ledger(analysis.path)
    if not (ledger.sent or ledger.bound or ledger.locations):
        return
    if not has_agy_current_bound_input(analysis.path, turn.start, rows[0], turn.turn.inputs[0]):
        raise AgyHostRecordError("Antigravity input row does not match its journal")
    absolute = {row.offset: row for row in rows}
    steered = tuple(
        (key, offset, input_row_digest(absolute[offset].fields))
        for key, offset in zip(turn.turn.inputs[1:], turn.steered_offsets, strict=True)
    )
    witness = ProviderRecordProjection(
        (0, 0),
        turn.turn.inputs[0],
        (turn.start, input_row_digest(rows[0].fields)),
        (),
        steered,
    )
    _verify_steered_rows(relative, turn.start, ledger, witness, bound=True)


def _agy_turn_view(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn
) -> tuple[tuple[RecordRow, ...], tuple[RecordRow, ...], tuple[RecordRow, ...]]:
    if turn.turn.origin is TurnOrigin.HARNESS:
        raise AgyHostRecordError("Antigravity projected turn is not an input turn")
    if not turn.turn.inputs or not turn.planner_offsets or turn.end <= turn.start:
        raise AgyHostRecordError("Antigravity projected turn has no provider planner evidence")
    rows, relative, planners = _agy_span(analysis, turn)
    _agy_journal_valid(analysis, turn, rows, relative)
    return rows, relative, planners


def read_agy_turn_reply_blocks(
    analysis: AgyRecordAnalysis, provider_turn_id: str
) -> tuple[str, ...]:
    _, _, planners = _agy_turn_view(analysis, agy_turn_for_identity(analysis, provider_turn_id))
    return _planner_blocks(planners)


def read_agy_turn_input_timestamp(
    analysis: AgyRecordAnalysis, provider_turn_id: str, input_key: str
) -> str | None:
    turn = agy_turn_for_identity(analysis, provider_turn_id)
    if input_key not in turn.turn.inputs:
        return None
    rows, _, _ = _agy_turn_view(analysis, turn)
    raw = rows[0].fields.get("created_at")
    return raw if isinstance(raw, str) else None


def read_agy_turn_reply_with_work(
    analysis: AgyRecordAnalysis,
    provider_turn_id: str,
    input_key: str,
    *,
    project_reply: Callable[[tuple[str, ...]], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    turn = agy_turn_for_identity(analysis, provider_turn_id)
    if not turn.turn.inputs or input_key not in turn.turn.inputs:
        return None
    _, relative, planners = _agy_turn_view(analysis, turn)
    attributed = frozenset(row.offset for row in planners)
    primary = turn.turn.inputs[0]
    bound = replace(relative[0], fields={**relative[0].fields, ROW_KEY: primary})
    selected = (bound, *_sealed_work_rows(relative, attributed, analysis.session_id))
    return project_reply(_planner_blocks(planners)), project_work_record(
        "antigravity", primary, selected, offset=turn.start, settled_tools_only=True
    )


def _agy_observation(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn, status: ProjectedTurnStatus
) -> TurnObservation | None:
    turn_id = _provider_turn_id(turn)
    origin = "cli" if turn.turn.origin is TurnOrigin.HARNESS else "input"
    if (origin == "cli" and not turn.planner_offsets) or (
        origin == "input" and not turn.turn.inputs
    ):
        return None
    if status is ProjectedTurnStatus.COMPLETED and origin == "input":
        _ = _agy_turn_view(analysis, turn)
    reason = (
        ProjectedTurnFailure.PROVIDER_FAILED
        if status is ProjectedTurnStatus.FAILED
        else ProjectedTurnFailure.INTERRUPTED
        if status is ProjectedTurnStatus.INTERRUPTED
        else None
    )
    return TurnObservation(
        ProjectedTurnResult(
            harness="antigravity",
            session_id=analysis.session_id,
            provider_turn_id=turn_id,
            provider_status=analysis.provider_statuses.get(turn_id),
        ),
        status,
        turn.turn.inputs,
        origin,
        normalized_stamp(turn.started_raw, "started_at"),
        normalized_stamp(turn.ended_raw, "ended_at"),
        reason,
        turn.failure_detail if status is ProjectedTurnStatus.FAILED else None,
    )


def scan_agy_context(
    analysis: AgyRecordAnalysis, *, now: datetime, writer_alive: bool
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    statuses = {
        turn.turn: turn.status for turn in analysis.ledger.settled(writer_alive=writer_alive).turns
    }
    turns: list[TurnObservation] = []
    for turn in analysis.turns:
        status = projected_turn_status(statuses.get(turn.turn.turn, turn.turn.status))
        if status is None:
            continue
        try:
            observed = _agy_observation(analysis, turn, status)
            if observed is not None:
                turns.append(observed)
        except (AgyHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "antigravity",
                    analysis.session_id,
                    f"agy:turn:{_provider_turn_id(turn)}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))


def scan_agy_record(
    home: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None = None,
) -> tuple[AgyRecordAnalysis | None, RecordScan]:
    try:
        analysis = analyze_agy_record(
            home, session_id, input_keys, live_stop_reasons=live_stop_reasons
        )
    except (AgyHostRecordError, OSError, TypeError, ValueError) as error:
        gap = projection_gap(
            "antigravity",
            session_id,
            f"agy:record:{session_id}",
            f"{type(error).__name__}: {error}",
            now,
        )
        return None, RecordScan((), (gap,))
    if analysis is None:
        return None, RecordScan()
    return analysis, scan_agy_context(analysis, now=now, writer_alive=writer_alive)
