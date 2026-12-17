from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from operator import not_
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.timeline_item import TimelineItem
from base.host.boundary.json_values import is_object_dict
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
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import LedgerStatus, LedgerTurn
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, RecordFile
from base.log import logger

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
    _shadow_ledger(data[: stop.end], session, input_keys or (input_key,), harness=False)
    return ClaudeHostRecord(
        session_id=session,
        turn_id=observed.input_row.uuid,
        stop_id=stop.uuid,
        input_keys=input_keys if len(input_keys) > 1 else (),
        start=start,
        end=start + stop.end,
        digest=sha256(data[: stop.end]).hexdigest(),
    )


def harness_turn_id(session: str, start: int) -> str:
    """The provider turn identity of a turn the CLI ran by itself from record offset `start`."""
    return key_uuid(f"meiva.claude-harness-turn.v1:{session}:{start}")


# meiva:note
# A turn the CLI ran by itself has no input row: its span runs from the record floor the resident
# held before the turn to the first main-chain row that ends a turn. The span must not carry a user
# row of an input the host delivered (`delivered`), since that turn is proved on its own.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
def prove_harness_turn(
    home: Path,
    workspace: Path,
    session: str,
    *,
    floor: ClaudeRecordFloor | None,
    delivered: frozenset[str] = frozenset(),
) -> ClaudeHostRecord:
    data = read_claude_record_append(
        home, workspace, session, floor=floor, max_bytes=MAX_BLOCK_BYTES
    )
    if isinstance(data, LocatorMiss):
        raise ClaudeHostRecordError(f"Claude appended record could not be verified: {data.reason}")
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate):
        raise ClaudeHostRecordError("Claude appended record cannot be decoded")
    for row in rows:
        fields = row.fields
        if fields.get("type") == "user" and fields.get("uuid") in delivered:
            raise ClaudeHostRecordError("Claude turn of its own carries a delivered input")
        if _ends_turn(row, session):
            closing = _last_block(rows, row)
            start = floor.offset if floor is not None else 0
            stop = closing.fields.get("uuid")
            if not isinstance(stop, str) or not stop:
                raise ClaudeHostRecordError("Claude closing row has no identity")
            _shadow_ledger(data[: closing.end], session, (), harness=True)
            return ClaudeHostRecord(
                origin="harness",
                session_id=session,
                turn_id=harness_turn_id(session, start),
                stop_id=stop,
                start=start,
                end=start + closing.end,
                digest=sha256(data[: closing.end]).hexdigest(),
            )
    raise ClaudeHostRecordError("Claude record does not close the turn of its own")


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
        turn_id=harness_turn_id(session, start),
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
    rows: Sequence[RecordRow], closed_at: int | None, session: str
) -> tuple[RecordRow, str]:
    stop = next((row for row in rows if row.offset == closed_at), None)
    stop = None if stop is None else _last_block(rows, stop)
    uuid = None if stop is None else stop.fields.get("uuid")
    if stop is None or not isinstance(uuid, str) or not uuid or not _ends_turn(stop, session):
        raise ClaudeHostRecordError("Claude closing row has no identity")
    return stop, uuid


# meiva:note
# Shadow check of the record ledger against the proof (decision 2026-12-18): the ledger folded from
# the same span must show one turn that consumed exactly the inputs the proof names (none for a turn
# the CLI ran by itself), closed as completed. It only logs: the proof still decides, and a ledger that
# cannot be read is a logged gap, never a failed proof.
# meiva:link docs/decisions/2026-12-18-external-cli-owns-its-truth.md
def _shadow_ledger(span: bytes, session: str, inputs: tuple[str, ...], *, harness: bool) -> None:
    rows = jsonl_rows(span)
    if isinstance(rows, Indeterminate):
        logger.warning("Claude record ledger could not decode a proved span of {}", session)
        return
    try:
        ledger = claude_ledger(((row.offset, row.fields) for row in rows), inputs)
    except (ValueError, TypeError, KeyError):
        logger.opt(exception=True).warning("Claude record ledger could not read a proved span")
        return
    turn = next((turn for turn in ledger.turns if turn.inputs == inputs), None)
    agrees = turn is not None and turn.status is LedgerStatus.COMPLETED and not ledger.redelivered
    if not agrees:
        logger.warning(
            "[{label}] {body}",
            label="ledger",
            event="claude_ledger_shadow_mismatch",
            body=f"Claude record ledger disagrees with the proof of session {session}",
            session_id=session,
            harness_turn=harness,
            proved_inputs=list(inputs),
            ledger_turns=[
                (item.origin.value, list(item.inputs), item.status.value) for item in ledger.turns
            ],
        )


# meiva:note
# The CLI writes one model message as a row per content block (a thinking block, then the text), and
# each row carries the message's stop reason. A turn closes with the message's last row, so the
# closing message's text is inside the proved span.
def _last_block(rows: Sequence[RecordRow], stop: RecordRow) -> RecordRow:
    message = _assistant_message(stop.fields)
    if message is None:
        return stop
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
