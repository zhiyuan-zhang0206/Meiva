from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import TurnOrigin
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.claude.transcript.window import transcript_path
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    Interrupt,
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import (
    LedgerTurn,
    TurnLedger,
)
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    decoded_rows,
    normalized_stamp,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projected_turn_status,
    projection_gap,
    provider_failure_detail,
)

from .record_reading import FollowedRecord, Span, SpanRows, TurnReading, file_span, follow_record
from .work_record import project_work_record

# meiva:link base/lm/harness/docs/host-turn.md


class ClaudeHostRecordError(RuntimeError): ...


def cli_turn_id(session: str, prompt: str) -> str:
    """The provider turn identity of a turn the CLI ran by itself: its opening row's prompt id."""
    return key_uuid(f"meiva.claude-cli-turn.v1:{session}:{prompt}")


def _assistant_message(fields: Mapping[str, object]) -> str | None:
    message = fields.get("message")
    if fields.get("type") != "assistant" or not is_object_dict(message):
        return None
    identifier = message.get("id")
    return identifier if isinstance(identifier, str) and identifier else None


def _reply_blocks(
    rows: Sequence[RecordRow],
    *,
    session_id: str,
    origin: str,
    turn_id: str,
    message_id: str,
) -> tuple[str, ...]:
    texts: list[str] = []
    seen_input = origin == "harness"
    for row in rows:
        fields = row.fields
        if origin == "input" and fields.get("uuid") == turn_id:
            seen_input = fields.get("type") == "user" and fields.get("sessionId") == session_id
        if seen_input and _reply_row(fields, session_id, message_id):
            _, entries = parse_row(ParseState(), fields, line=row.offset)
            texts.extend(
                entry.text for entry in entries if isinstance(entry, AgentText) and entry.complete
            )
    if not seen_input:
        raise ClaudeHostRecordError("Claude reply record has no matching input")
    return tuple(texts)


def _reply_row(fields: Mapping[str, object], session_id: str, message_id: str) -> bool:
    candidate = fields.get("message")
    return (
        fields.get("sessionId") == session_id
        and fields.get("isSidechain") is False
        and is_object_dict(candidate)
        and candidate.get("id") == message_id
    )


@dataclass(frozen=True, slots=True)
class _Opening:
    offset: int
    uuid: object
    at: object


@dataclass(frozen=True, slots=True)
class _Closing:
    """A row that can end a turn; `message` is set when it is a block of a model message."""

    span: Span
    uuid: object
    at: object
    message: str | None
    # Whether the row states, for this session's main conversation, that the turn ended.
    ends_turn: bool


@dataclass(frozen=True, slots=True)
class ClaudeRecordContext:
    session_id: str
    rows: SpanRows
    ledger: TurnLedger
    turns_by_id: Mapping[str, LedgerTurn]
    openings: Mapping[str, _Opening]
    closings: Mapping[int, _Closing]
    last_blocks: Mapping[str, _Closing]
    failures: Mapping[str, str]
    failures_by_offset: Mapping[int, str]
    complete: bool


class ClaudeRecordReader:
    """What the rows read so far say about the session's turns."""

    def __init__(self, session_id: str, keys: tuple[str, ...]) -> None:
        self._session = session_id
        self._turns = TurnReading(keys, key_uuid)
        self._state = ParseState()
        self._decodable = True
        self._current: str | None = None
        self._openings: dict[str, _Opening] = {}
        self._closings: dict[int, _Closing] = {}
        self._last_blocks: dict[str, _Closing] = {}
        self._failures: dict[str, str] = {}
        self._failures_by_offset: dict[int, str] = {}

    def extend(self, keys: tuple[str, ...]) -> bool:
        return self._turns.extend(keys)

    def take(self, start: int, data: bytes) -> None:
        entries: list[AnyEntry] = []
        rows = decoded_rows(start, data)
        self._decodable &= len(rows) == data.count(b"\n")
        for row in rows:
            self._state, parsed = parse_row(self._state, row.row, line=row.offset)
            entries.extend(parsed)
            for entry in parsed:
                self._note_turn(row, entry)
            self._note_closing(row, parsed)
        self._turns.take(entries)

    def _note_turn(self, row: FileRow, entry: AnyEntry) -> None:
        if entry.record != MAIN_RECORD:
            return
        if isinstance(entry, HumanInput) and not entry.joined_running_turn:
            name = entry.turn if isinstance(entry.turn, str) else f"{entry.record}:{entry.key}"
            self._current = name
            opening = _Opening(row.offset, row.row.get("uuid"), row.row.get("timestamp"))
            _ = self._openings.setdefault(name, opening)
        elif isinstance(entry, Failure) and entry.message.strip():
            self._failures_by_offset[row.offset] = entry.message
            if self._current is not None:
                self._failures[self._current] = entry.message

    def _note_closing(self, row: FileRow, parsed: Sequence[AnyEntry]) -> None:
        fields = row.row
        message = _assistant_message(fields)
        closes = any(isinstance(entry, (Failure, Interrupt, TurnEnd)) for entry in parsed)
        if not closes and message not in self._last_blocks:
            return
        main = fields.get("isSidechain") is False
        closing = _Closing(
            Span(row.offset, row.end),
            fields.get("uuid"),
            fields.get("timestamp"),
            message,
            main
            and fields.get("sessionId") == self._session
            and any(isinstance(entry, TurnEnd) for entry in parsed),
        )
        if closes:
            self._closings[row.offset] = closing
        if main and message is not None:
            self._last_blocks[message] = closing

    def context(self, rows: SpanRows, *, complete: bool = False) -> ClaudeRecordContext:
        ledger = self._turns.ledger()
        return ClaudeRecordContext(
            self._session,
            rows,
            ledger,
            {
                claude_turn_identity(self._session, turn): turn
                for turn in reversed(ledger.turns)
                if turn.origin is TurnOrigin.HARNESS or turn.inputs
            },
            dict(self._openings),
            dict(self._closings),
            dict(self._last_blocks),
            dict(self._failures),
            dict(self._failures_by_offset),
            complete and self._decodable,
        )


type ClaudeReading = FollowedRecord[ClaudeRecordReader]


def _record_rows(start: int, data: bytes) -> tuple[RecordRow, ...]:
    return tuple(RecordRow(row.offset, row.end, row.row) for row in decoded_rows(start, data))


def follow_claude_record(
    home: Path,
    workspace: Path,
    session_id: str,
    input_keys: Sequence[str],
    held: ClaudeReading | None = None,
) -> tuple[ClaudeRecordContext, ClaudeReading] | None:
    """The record as it is now, read on from `held` when that still fits it."""
    path = transcript_path(home, workspace, session_id)
    if path is None:
        return None
    keys = tuple(dict.fromkeys(input_keys))
    with path.open("rb") as handle:
        reading = follow_record(
            held, path, handle, keys, lambda: ClaudeRecordReader(session_id, keys)
        )
    rows = SpanRows(file_span(path, reading.mark.info), _record_rows)
    complete = 0 < reading.mark.end == reading.mark.info.st_size
    return reading.reader.context(rows, complete=complete), reading


def load_claude_context(
    home: Path, workspace: Path, session_id: str, input_keys: Sequence[str]
) -> ClaudeRecordContext | None:
    read = follow_claude_record(home, workspace, session_id, input_keys)
    return None if read is None else read[0]


def claude_turn_identity(session: str, turn: LedgerTurn) -> str:
    if turn.origin is TurnOrigin.HARNESS:
        return cli_turn_id(session, turn.turn)
    if not turn.inputs:
        raise ClaudeHostRecordError("Claude input turn carries no inbox input")
    return key_uuid(turn.inputs[0])


def claude_turn_for_identity(context: ClaudeRecordContext, turn_id: str) -> LedgerTurn:
    turn = context.turns_by_id.get(turn_id)
    if turn is not None:
        return turn
    raise ClaudeHostRecordError("Claude record has no such turn")


@dataclass(frozen=True, slots=True)
class _ClaudeTurnView:
    span: Span
    message_id: str


def _closing_row(context: ClaudeRecordContext, closed_at: int | None) -> _Closing:
    stop = None if closed_at is None else context.closings.get(closed_at)
    if stop is None:
        raise ClaudeHostRecordError("Claude closing row has no identity")
    # The CLI writes one row per model message block, each with the stop reason.
    # Include the last block so the closing message's text is inside the proved span.
    last = None if stop.message is None else context.last_blocks.get(stop.message)
    if last is not None and last.span.offset >= stop.span.offset:
        stop = last
    if not isinstance(stop.uuid, str) or not stop.uuid or not stop.ends_turn:
        raise ClaudeHostRecordError("Claude closing row has no identity")
    return stop


def _claude_turn_view(context: ClaudeRecordContext, turn: LedgerTurn) -> _ClaudeTurnView:
    opening = context.openings.get(turn.turn)
    if opening is None:
        raise ClaudeHostRecordError("Claude record turn has no opening row")
    stop = _closing_row(context, turn.closed_at)
    if turn.origin is not TurnOrigin.HARNESS and (
        not turn.inputs or opening.uuid != key_uuid(turn.inputs[0])
    ):
        raise ClaudeHostRecordError("Claude record does not prove this turn's input")
    if stop.message is None:
        raise ClaudeHostRecordError("Claude reply record has an unexpected closing row")
    if opening.offset > stop.span.offset:
        raise ClaudeHostRecordError("Claude turn record span is empty")
    return _ClaudeTurnView(Span(opening.offset, stop.span.end), stop.message)


def _claude_reply_blocks(
    context: ClaudeRecordContext, turn: LedgerTurn, view: _ClaudeTurnView, rows: Sequence[RecordRow]
) -> tuple[str, ...]:
    return _reply_blocks(
        rows,
        session_id=context.session_id,
        origin="harness" if turn.origin is TurnOrigin.HARNESS else "input",
        turn_id=claude_turn_identity(context.session_id, turn),
        message_id=view.message_id,
    )


def read_claude_turn_reply_blocks(
    context: ClaudeRecordContext, provider_turn_id: str
) -> tuple[str, ...]:
    turn = claude_turn_for_identity(context, provider_turn_id)
    view = _claude_turn_view(context, turn)
    return _claude_reply_blocks(context, turn, view, context.rows.read(view.span))


def read_claude_turn_reply(context: ClaudeRecordContext, provider_turn_id: str) -> str:
    return "\n".join(read_claude_turn_reply_blocks(context, provider_turn_id))


def read_claude_turn_reply_with_work[T](
    context: ClaudeRecordContext,
    provider_turn_id: str,
    input_key: str | None,
    *,
    project_reply: Callable[[tuple[str, ...]], T],
) -> tuple[T, tuple[TimelineItem, ...]] | None:
    turn = claude_turn_for_identity(context, provider_turn_id)
    if input_key is not None and input_key not in turn.inputs:
        return None
    view = _claude_turn_view(context, turn)
    rows = context.rows.read(view.span)
    return project_reply(_claude_reply_blocks(context, turn, view, rows)), project_work_record(
        "claude_code",
        None if turn.origin is TurnOrigin.HARNESS else turn.inputs[0],
        tuple(
            row
            for row in rows
            if row.fields.get("sessionId") == context.session_id
            and row.fields.get("isSidechain") is False
        ),
        input_keys=turn.inputs,
    )


def count_rewritten_notes(context: ClaudeRecordContext, provider_turn_id: str) -> int:
    """How many texts of the turn the API replaced with a summary in a `thinking` block.

    Only the block's signature names them (`narration`), and its format is not documented. So this
    is a figure for the log, and nothing may depend on it."""
    view = _claude_turn_view(context, claude_turn_for_identity(context, provider_turn_id))
    return sum(
        _is_rewritten_note(block)
        for row in context.rows.read(view.span)
        if row.fields.get("type") == "assistant" and row.fields.get("isSidechain") is False
        for block in _content_blocks(row.fields.get("message"))
    )


def _content_blocks(message: object) -> Sequence[object]:
    content = message.get("content") if is_object_dict(message) else None
    return content if is_object_list(content) else ()


def _is_rewritten_note(block: object) -> bool:
    if not is_object_dict(block) or block.get("type") != "thinking":
        return False
    signature = block.get("signature")
    if not isinstance(signature, str):
        return False
    try:
        # Lenient decoding: the padding may be missing, and other characters are skipped.
        return b"narration" in b64decode(signature + "==")
    except ValueError:
        return False  # Not the format known here, so nothing to count.


def _claude_observation(
    context: ClaudeRecordContext,
    turn: LedgerTurn,
    origin: Literal["input", "harness"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    opening = context.openings.get(turn.turn)
    closing = None if turn.closed_at is None else context.closings.get(turn.closed_at)
    if status is ProjectedTurnStatus.COMPLETED:
        _ = _claude_turn_view(context, turn)
    failure_reason = (
        ProjectedTurnFailure.PROVIDER_FAILED
        if status is ProjectedTurnStatus.FAILED
        else ProjectedTurnFailure.INTERRUPTED
        if status is ProjectedTurnStatus.INTERRUPTED
        else None
    )
    if status is ProjectedTurnStatus.FAILED:
        raw_detail = (
            context.failures_by_offset.get(turn.closed_at) if turn.closed_at is not None else None
        ) or context.failures.get(turn.turn)
        detail: str | None = provider_failure_detail(
            "claude_code", raw_detail, source="claude_record"
        )
    else:
        detail = None
    return TurnObservation(
        ProjectedTurnResult(
            harness="claude_code",
            session_id=context.session_id,
            provider_turn_id=claude_turn_identity(context.session_id, turn),
        ),
        status,
        turn.inputs,
        origin,
        normalized_stamp(None if opening is None else opening.at, "started_at"),
        normalized_stamp(None if closing is None else closing.at, "ended_at"),
        failure_reason,
        detail,
    )


def scan_claude_context(
    context: ClaudeRecordContext, *, now: datetime, writer_alive: bool
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    turns: list[TurnObservation] = []
    for turn in context.ledger.settled(writer_alive=writer_alive).turns:
        origin = "harness" if turn.origin is TurnOrigin.HARNESS else "input"
        status = projected_turn_status(turn.status)
        if status is None or (origin == "input" and not turn.inputs):
            continue
        try:
            turns.append(_claude_observation(context, turn, origin, status))
        except (ClaudeHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "claude_code",
                    context.session_id,
                    f"claude:turn:{turn.turn}",
                    f"{type(error).__name__}: {error}",
                    now,
                    input_keys=tuple(turn.inputs),
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))


def scan_claude_record(
    home: Path,
    workspace: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
) -> tuple[ClaudeRecordContext | None, RecordScan]:
    try:
        context = load_claude_context(home, workspace, session_id, input_keys)
    except (ClaudeHostRecordError, OSError, TypeError, ValueError) as error:
        gap = projection_gap(
            "claude_code",
            session_id,
            "claude:record",
            f"{type(error).__name__}: {error}",
            now,
            input_keys=None,
        )
        return None, RecordScan((), (gap,))
    if context is None:
        return None, RecordScan()
    return context, scan_claude_context(context, now=now, writer_alive=writer_alive)


def claude_record_signature(home: Path, workspace: Path, session_id: str) -> tuple[int, ...] | None:
    path = transcript_path(home, workspace, session_id)
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
