from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from operator import not_
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.timeline_item import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import TurnOrigin
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.ledger import claude_ledger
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
from base.lm.harness.claude.transcript.window import (
    input_wire_ids,
    merged_input_wire_ids,
    transcript_path,
)
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow, jsonl_rows
from base.lm.harness.session.transcript.entries import (
    AgentText,
    Failure,
    HumanInput,
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import LedgerStatus, LedgerTurn, TurnLedger
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    stamp_of,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)

from .work_record import project_work_record

# meiva:link base/lm/harness/docs/host-turn.md


class ClaudeHostRecordError(RuntimeError): ...


def _is_input(origin: str) -> bool:
    return origin == "input"


class ClaudeHostRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    origin: Literal["input", "harness"] = Field(default="input", exclude_if=_is_input)
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    input_keys: tuple[str, ...] = Field(default=(), exclude_if=not_)
    stop_id: str = Field(min_length=1, max_length=256)
    start: int = Field(default=0, ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES:
            raise ValueError("Claude sealed turn exceeds its record span budget")
        return self


def prove_host_turn(
    home: Path,
    workspace: Path,
    session: str,
    input_key: str,
    *,
    floor: ClaudeRecordFloor | None = None,
    input_keys: tuple[str, ...] = (),
) -> ClaudeHostRecord:
    data = read_claude_record_append(
        home, workspace, session, floor=floor, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeHostRecordError(f"Claude appended record could not be verified: {data.reason}")
    attempt = InputAttempt(RecordBinding(session, session, 1), input_key, input_key)
    if input_keys and (input_keys[0] != input_key or len(set(input_keys)) != len(input_keys)):
        raise ClaudeHostRecordError("Claude steering receipt sequence is invalid")
    observed = inspect_claude_append(data, attempt, steered=input_keys[1:])
    stop = observed.seal_row
    if (
        stop is None
        or observed.input_row is None
        or not isinstance(observed.reconciled.output, ConfirmedOutput)
        or observed.input_row.uuid != key_uuid(input_key)
    ):
        raise ClaudeHostRecordError(
            "Claude record does not prove this turn's input and closing row"
        )
    start = floor.offset if floor is not None else 0
    return ClaudeHostRecord(
        session_id=session,
        turn_id=observed.input_row.uuid,
        stop_id=stop.uuid,
        input_keys=input_keys if len(input_keys) > 1 else (),
        start=start,
        end=start + stop.end,
        digest=sha256(data[: stop.end]).hexdigest(),
    )


def cli_turn_id(session: str, prompt: str) -> str:
    """The provider turn identity of a turn the CLI ran by itself: its opening row's prompt id."""
    return key_uuid(f"meiva.claude-cli-turn.v1:{session}:{prompt}")


# meiva:note
# The turns the CLI ran by itself since record offset `since` (where this CLI process began), each
# completed with no input of ours: the record ledger over the record's tail shows them. Each is located
# by its opening row (the rows of its prompt id), not by a floor held in memory, so a turn whose close
# the resident reads late, after the CLI already ran the next input, is still proved, and a resident
# that restarted proves only the turns of its own process. A turn still open or left unclosed is not
# proved.
# meiva:link docs/decisions/2026-12-18-external-cli-owns-its-truth.md
def prove_cli_turns(
    home: Path, workspace: Path, session: str, *, since: int, known: Collection[str] = ()
) -> tuple[ClaudeHostRecord, ...]:
    path = transcript_path(home, workspace, session)
    if path is None:
        raise ClaudeHostRecordError("Claude record of the session is missing")
    record = RecordFile(path)
    block = record.rows_before(record.complete_end(), MAX_BLOCK_BYTES)
    rows = tuple(RecordRow(row.offset, row.end, row.row) for row in block.rows)
    ledger = claude_ledger(((row.offset, row.fields) for row in rows), ())
    proofs: list[ClaudeHostRecord] = []
    for turn in ledger.turns:
        if (
            turn.origin is not TurnOrigin.HARNESS
            or turn.inputs
            or turn.status is not LedgerStatus.COMPLETED
        ):
            continue
        if cli_turn_id(session, turn.turn) in known:
            continue
        opening = next((row for row in rows if row.fields.get("promptId") == turn.turn), None)
        if opening is None or opening.offset < since:
            continue
        proofs.append(_cli_turn_proof(home, workspace, session, rows, turn, opening))
    return tuple(proofs)


def _cli_turn_proof(
    home: Path,
    workspace: Path,
    session: str,
    rows: Sequence[RecordRow],
    turn: LedgerTurn,
    opening: RecordRow,
) -> ClaudeHostRecord:
    stop, uuid = _closing_row(rows, turn.closed_at, session)
    data = read_record_span(
        home, workspace, session, low=opening.offset, end=stop.end, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeHostRecordError(f"Claude record span could not be read: {data.reason}")
    return ClaudeHostRecord(
        origin="harness",
        session_id=session,
        turn_id=cli_turn_id(session, turn.turn),
        stop_id=uuid,
        start=opening.offset,
        end=stop.end,
        digest=sha256(data).hexdigest(),
    )


# meiva:note
# An input the CLI joined to a turn of its own (a `queued_command` attachment naming its uuid) is
# answered by that turn. The span runs from the floor the resident held before the turn to the row
# that closes it, and the record ledger must show that the turn the floor opens is the CLI's own,
# consumed this input and completed. The proof is a turn of the CLI's own that names the input.
# meiva:link docs/decisions/2026-12-18-external-cli-owns-its-truth.md
def prove_absorbed_turn(
    home: Path,
    workspace: Path,
    session: str,
    input_key: str,
    *,
    floor: ClaudeRecordFloor | None,
) -> ClaudeHostRecord:
    data = read_claude_record_append(
        home, workspace, session, floor=floor, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeHostRecordError(f"Claude appended record could not be verified: {data.reason}")
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate):
        raise ClaudeHostRecordError("Claude appended record cannot be decoded")
    turn = _own_turn(rows, input_key)
    stop, uuid = _closing_row(rows, turn.closed_at, session)
    start = floor.offset if floor is not None else 0
    return ClaudeHostRecord(
        origin="harness",
        session_id=session,
        turn_id=cli_turn_id(session, turn.turn),
        input_keys=(input_key,),
        stop_id=uuid,
        start=start,
        end=start + stop.end,
        digest=sha256(data[: stop.end]).hexdigest(),
    )


# meiva:note
# Which of `keys` the CLI took, read from the tail of the session's record (decision 2026-12-18, rule
# 3): an input is consumed when its uuid is a user row's, or a merged `queued_command`'s
# `source_uuid`. A session with no record consumed nothing. The tail holds the running turn, which
# is where an input steered into it can appear.
def consumed_claude_inputs(
    home: Path, workspace: Path, session: str, keys: Sequence[str]
) -> frozenset[str]:
    path = transcript_path(home, workspace, session)
    if path is None:
        return frozenset()
    record = RecordFile(path)
    rows = record.rows_before(record.complete_end(), MAX_BLOCK_BYTES).rows
    seen = {*input_wire_ids(rows), *merged_input_wire_ids(rows)}
    return frozenset(key for key in keys if key_uuid(key) in seen)


def _own_turn(rows: Sequence[RecordRow], input_key: str) -> LedgerTurn:
    ledger = claude_ledger(((row.offset, row.fields) for row in rows), (input_key,))
    turn = ledger.turns[0] if ledger.turns else None
    if (
        turn is None
        or turn.origin is not TurnOrigin.HARNESS
        or turn.inputs != (input_key,)
        or turn.status is not LedgerStatus.COMPLETED
        or ledger.redelivered
    ):
        raise ClaudeHostRecordError("Claude record does not show its own turn taking this input")
    return turn


def _closing_row(
    rows: Sequence[RecordRow],
    closed_at: int | None,
    session: str,
    last_blocks: Mapping[str, FileRow] | None = None,
    by_offset: Mapping[int, RecordRow] | None = None,
) -> tuple[RecordRow, str]:
    stop = (
        by_offset.get(closed_at)
        if by_offset is not None and closed_at is not None
        else next((row for row in rows if row.offset == closed_at), None)
    )
    stop = None if stop is None else _last_block(rows, stop, last_blocks)
    uuid = None if stop is None else stop.fields.get("uuid")
    if stop is None or not isinstance(uuid, str) or not uuid or not _ends_turn(stop, session):
        raise ClaudeHostRecordError("Claude closing row has no identity")
    return stop, uuid


# meiva:note
# The CLI writes one model message as a row per content block (a thinking block, then the text), and
# each row carries the message's stop reason. A turn closes with the message's last row, so the
# closing message's text is inside the proved span.
def _last_block(
    rows: Sequence[RecordRow],
    stop: RecordRow,
    last_blocks: Mapping[str, FileRow] | None = None,
) -> RecordRow:
    message = _assistant_message(stop.fields)
    if message is None:
        return stop
    if last_blocks is not None and message in last_blocks:
        found = last_blocks[message]
        if found.offset >= stop.offset:
            return RecordRow(found.offset, found.end, found.row)
    return next(
        (
            row
            for row in reversed(rows)
            if row.offset >= stop.offset
            and _assistant_message(row.fields) == message
            and row.fields.get("isSidechain") is False
        ),
        stop,
    )


def _assistant_message(fields: Mapping[str, object]) -> str | None:
    message = fields.get("message")
    if fields.get("type") != "assistant" or not is_object_dict(message):
        return None
    identifier = message.get("id")
    return identifier if isinstance(identifier, str) and identifier else None


def _ends_turn(row: RecordRow, session: str) -> bool:
    fields = row.fields
    if fields.get("sessionId") != session or fields.get("isSidechain") is not False:
        return False
    _, entries = parse_row(ParseState(), fields, line=row.offset)
    return any(isinstance(entry, TurnEnd) for entry in entries)


def read_host_reply(home: Path, workspace: Path, evidence: ClaudeHostRecord) -> str:
    rows = _sealed_rows(home, workspace, evidence)
    return _reply_text(rows, evidence, _stop_message(rows[-1], evidence))


def read_claude_sealed_rows(
    home: Path, workspace: Path, evidence: ClaudeHostRecord
) -> tuple[RecordRow, ...]:
    return _sealed_rows(home, workspace, evidence)


def read_claude_input_timestamp(
    home: Path, workspace: Path, evidence: ClaudeHostRecord, input_key: str
) -> str | None:
    rows = _sealed_rows(home, workspace, evidence)
    anchor = None if evidence.origin == "harness" else _sealed_input(rows, evidence, input_key)
    if anchor is None:
        return None
    row = next(row for row in rows if row.offset == anchor.offset)
    raw = row.fields.get("timestamp")
    return raw if isinstance(raw, str) else None


def read_claude_reply_with_work(
    home: Path,
    workspace: Path,
    evidence: ClaudeHostRecord,
    input_key: str,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    rows = _sealed_rows(home, workspace, evidence)
    body = public_text(_reply_text(rows, evidence, _stop_message(rows[-1], evidence)))
    if evidence.origin == "harness" or (
        evidence.input_keys and input_key != evidence.input_keys[0]
    ):
        return None
    anchor = _sealed_input(rows, evidence, input_key)
    if anchor is None:
        return None
    attributed = tuple(
        row
        for row in rows
        if row.end >= anchor.end
        and row.fields.get("sessionId") == evidence.session_id
        and row.fields.get("isSidechain") is False
    )
    return body, project_work_record(
        "claude_code", input_key, attributed, offset=evidence.start, input_keys=evidence.input_keys
    )


def _sealed_rows(home: Path, workspace: Path, evidence: ClaudeHostRecord) -> tuple[RecordRow, ...]:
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
        raise ClaudeHostRecordError("Claude reply record no longer matches its sealed span")
    data = span[evidence.start - read_start :]
    if sha256(data).hexdigest() != evidence.digest:
        raise ClaudeHostRecordError("Claude reply record no longer matches its sealed span")
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise ClaudeHostRecordError("Claude reply record cannot be decoded")
    return rows


def _sealed_input(
    rows: tuple[RecordRow, ...], evidence: ClaudeHostRecord, input_key: str
) -> RowRef | None:
    root = evidence.input_keys[0] if evidence.input_keys else input_key
    if key_uuid(root) != evidence.turn_id or (
        root != input_key and input_key not in evidence.input_keys
    ):
        return None
    binding = RecordBinding(evidence.session_id, evidence.session_id, 1)
    observed = inspect_claude_rows(
        rows, InputAttempt(binding, root, root), steered=evidence.input_keys[1:]
    )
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
    if root == input_key:
        return anchor
    joined = inspect_claude_rows(rows, InputAttempt(binding, input_key, input_key)).input_row
    return joined if joined is not None and anchor.offset < joined.offset < stop.offset else None


def _stop_message(stop: RecordRow, evidence: ClaudeHostRecord) -> str:
    message = stop.fields.get("message")
    _, entries = parse_row(ParseState(), stop.fields, line=stop.offset)
    if (
        stop.fields.get("uuid") != evidence.stop_id
        or stop.fields.get("sessionId") != evidence.session_id
        or not is_object_dict(message)
        or not isinstance(message_id := message.get("id"), str)
        or not any(isinstance(entry, TurnEnd) for entry in entries)
    ):
        raise ClaudeHostRecordError("Claude reply record has an unexpected closing row")
    return message_id


def _reply_text(rows: Sequence[RecordRow], evidence: ClaudeHostRecord, message_id: str) -> str:
    texts: list[str] = []
    seen_input = evidence.origin == "harness"
    for row in rows:
        fields = row.fields
        if evidence.origin == "input" and fields.get("uuid") == evidence.turn_id:
            seen_input = (
                fields.get("type") == "user" and fields.get("sessionId") == evidence.session_id
            )
        if seen_input and _reply_row(fields, evidence.session_id, message_id):
            _, entries = parse_row(ParseState(), fields, line=row.offset)
            texts.extend(
                entry.text for entry in entries if isinstance(entry, AgentText) and entry.complete
            )
    if not seen_input:
        raise ClaudeHostRecordError("Claude reply record has no matching input")
    return "\n".join(texts)


def _reply_row(fields: Mapping[str, object], session_id: str, message_id: str) -> bool:
    candidate = fields.get("message")
    return (
        fields.get("sessionId") == session_id
        and fields.get("isSidechain") is False
        and is_object_dict(candidate)
        and candidate.get("id") == message_id
    )


@dataclass(frozen=True, slots=True)
class ClaudeRecordContext:
    home: Path
    workspace: Path
    session_id: str
    rows: tuple[FileRow, ...]
    record_rows: tuple[RecordRow, ...]
    record_rows_by_offset: Mapping[int, RecordRow]
    ledger: TurnLedger
    openings: Mapping[str, FileRow]
    rows_by_offset: Mapping[int, FileRow]
    last_blocks: Mapping[str, FileRow]
    failures: Mapping[str, str]


def _record_rows(path: Path) -> tuple[FileRow, ...]:
    return RecordFile(path).rows_after(0).rows


def _row_index(
    rows: Sequence[FileRow],
) -> tuple[dict[str, FileRow], dict[str, FileRow], dict[str, str]]:
    current: str | None = None
    openings: dict[str, FileRow] = {}
    last_blocks: dict[str, FileRow] = {}
    failures: dict[str, str] = {}
    state = ParseState()
    for row in rows:
        message = _assistant_message(row.row)
        if message is not None and row.row.get("isSidechain") is False:
            last_blocks[message] = row
        state, entries = parse_row(state, row.row, line=row.offset)
        for entry in entries:
            name = (
                entry.turn
                if isinstance(entry.turn, str)
                else f"{entry.record}:{entry.key}"
                if isinstance(entry, (HumanInput,))
                else None
            )
            if name is not None and isinstance(entry, HumanInput):
                current = name
                _ = openings.setdefault(name, row)
            if isinstance(entry, Failure) and current is not None:
                failures[current] = entry.message
    return openings, last_blocks, failures


def load_claude_context(
    home: Path, workspace: Path, session_id: str, input_keys: Sequence[str]
) -> ClaudeRecordContext | None:
    path = transcript_path(home, workspace, session_id)
    if path is None:
        return None
    rows = _record_rows(path)
    ledger = claude_ledger(((row.offset, row.row) for row in rows), input_keys)
    openings, last_blocks, failures = _row_index(rows)
    return ClaudeRecordContext(
        home,
        workspace,
        session_id,
        rows,
        tuple(RecordRow(row.offset, row.end, row.row) for row in rows),
        {row.offset: RecordRow(row.offset, row.end, row.row) for row in rows},
        ledger,
        openings,
        {row.offset: row for row in rows},
        last_blocks,
        failures,
    )


def claude_turn_identity(session: str, turn: LedgerTurn) -> str:
    if turn.origin is TurnOrigin.HARNESS:
        return cli_turn_id(session, turn.turn)
    if not turn.inputs:
        raise ClaudeHostRecordError("Claude input turn carries no inbox input")
    return key_uuid(turn.inputs[0])


def claude_turn_for_identity(context: ClaudeRecordContext, turn_id: str) -> LedgerTurn:
    for turn in context.ledger.turns:
        try:
            identity = claude_turn_identity(context.session_id, turn)
        except ClaudeHostRecordError:
            continue
        if identity == turn_id:
            return turn
    raise ClaudeHostRecordError("Claude record has no such turn")


def _merged_wires(row: Mapping[str, object]) -> set[str]:
    merged = row.get("mergedSendUuids")
    return {wire for wire in merged if isinstance(wire, str)} if is_object_list(merged) else set()


def _claude_opening(context: ClaudeRecordContext, turn: LedgerTurn) -> FileRow:
    opening = context.openings.get(turn.turn)
    if opening is None:
        raise ClaudeHostRecordError("Claude record turn has no opening row")
    return opening


def _validate_claude_input_evidence(
    data: bytes,
    session: str,
    turn: LedgerTurn,
    opening: FileRow,
    stop_id: str,
) -> tuple[str, tuple[str, ...]]:
    root = turn.inputs[0]
    turn_id = key_uuid(root)
    merged = _merged_wires(opening.row)
    merged_others = merged - {key_uuid(root)}
    receipt_keys = tuple(key for key in turn.inputs if key_uuid(key) not in merged_others)
    input_keys = receipt_keys if len(receipt_keys) > 1 else ()
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise ClaudeHostRecordError("Claude turn record cannot be decoded")
    observed = inspect_claude_rows(
        rows,
        InputAttempt(RecordBinding(session, session, 1), root, root),
        steered=receipt_keys[1:],
    )
    if (
        not isinstance(observed.reconciled.output, ConfirmedOutput)
        or observed.input_row is None
        or observed.input_row.uuid != turn_id
        or observed.seal_row is None
        or observed.seal_row.uuid != stop_id
        or observed.seal_row.end != len(data)
    ):
        raise ClaudeHostRecordError("Claude record does not prove this turn")
    return turn_id, input_keys


def claude_turn_evidence(context: ClaudeRecordContext, turn: LedgerTurn) -> ClaudeHostRecord:
    session = context.session_id
    opening = _claude_opening(context, turn)
    stop, stop_id = _closing_row(
        context.record_rows,
        turn.closed_at,
        session,
        context.last_blocks,
        context.record_rows_by_offset,
    )
    start, end = opening.offset, stop.end
    if not 0 < end - start <= MAX_BLOCK_BYTES:
        raise ClaudeHostRecordError("Claude turn record span exceeds its read budget")
    data = read_record_span(
        context.home, context.workspace, session, low=start, end=end, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeHostRecordError("Claude turn record span is unreadable")
    origin = "harness" if turn.origin is TurnOrigin.HARNESS else "input"
    if origin == "input":
        if not turn.inputs:
            raise ClaudeHostRecordError("Claude input turn carries no inbox input")
        turn_id, input_keys = _validate_claude_input_evidence(data, session, turn, opening, stop_id)
    else:
        turn_id = cli_turn_id(session, turn.turn)
        input_keys = turn.inputs
    return ClaudeHostRecord(
        origin=origin,
        session_id=session,
        turn_id=turn_id,
        input_keys=input_keys,
        stop_id=stop_id,
        start=start,
        end=end,
        digest=sha256(data).hexdigest(),
    )


def _normalized_stamp(value: object, name: str) -> str | None:
    if value is None:
        return None
    parsed = stamp_of(value)
    if parsed is None:
        raise ValueError(f"Invalid {name} timestamp")
    return parsed.astimezone(UTC).isoformat()


def _claude_status(status: LedgerStatus) -> ProjectedTurnStatus:
    match status:
        case LedgerStatus.COMPLETED:
            return ProjectedTurnStatus.COMPLETED
        case LedgerStatus.FAILED:
            return ProjectedTurnStatus.FAILED
        case LedgerStatus.INTERRUPTED:
            return ProjectedTurnStatus.INTERRUPTED
        case LedgerStatus.OPEN:
            raise ClaudeHostRecordError("An open Claude turn is not projected")


def _claude_observation(
    context: ClaudeRecordContext,
    session_id: str,
    turn: LedgerTurn,
    *,
    origin: Literal["input", "cli"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    identity = claude_turn_identity(session_id, turn)
    opening = context.openings.get(turn.turn)
    closing = context.rows_by_offset.get(turn.closed_at) if turn.closed_at is not None else None
    started_at = _normalized_stamp(
        None if opening is None else opening.row.get("timestamp"), "started_at"
    )
    ended_at = _normalized_stamp(
        None if closing is None else closing.row.get("timestamp"), "ended_at"
    )
    if status is ProjectedTurnStatus.COMPLETED:
        _ = claude_turn_evidence(context, turn)
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    if status is ProjectedTurnStatus.FAILED:
        failure_reason = ProjectedTurnFailure.PROVIDER_FAILED
        failure_detail = context.failures.get(turn.turn)
    elif status is ProjectedTurnStatus.INTERRUPTED:
        failure_reason = ProjectedTurnFailure.INTERRUPTED
    result = ProjectedTurnResult(
        harness="claude_code", session_id=session_id, provider_turn_id=identity
    )
    return TurnObservation(
        result,
        status,
        turn.inputs,
        origin,
        started_at,
        ended_at,
        failure_reason,
        failure_detail,
    )


def scan_claude_record(
    home: Path,
    workspace: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    try:
        context = load_claude_context(home, workspace, session_id, input_keys)
        if context is None:
            return RecordScan()
        settled = context.ledger.settled(writer_alive=writer_alive)
    except (ClaudeHostRecordError, OSError, TypeError, ValueError) as error:
        return RecordScan(
            gaps=(
                projection_gap(
                    "claude_code",
                    session_id,
                    "claude:record",
                    f"{type(error).__name__}: {error}",
                    now,
                ),
            )
        )
    turns: list[TurnObservation] = []
    for turn in settled.turns:
        if turn.status is LedgerStatus.OPEN:
            continue
        origin = "cli" if turn.origin is TurnOrigin.HARNESS else "input"
        if origin == "input" and not turn.inputs:
            continue
        try:
            turns.append(
                _claude_observation(
                    context,
                    session_id,
                    turn,
                    origin=origin,
                    status=_claude_status(turn.status),
                )
            )
        except (ClaudeHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "claude_code",
                    session_id,
                    f"claude:turn:{turn.turn}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))
