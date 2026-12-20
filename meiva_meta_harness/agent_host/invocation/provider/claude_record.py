from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projected_turn_status,
    projection_gap,
)
from meiva_meta_harness.harness import TurnOrigin
from meiva_meta_harness.harness.claude.delivery import key_uuid
from meiva_meta_harness.harness.claude.transcript.parse import ParseState, parse_row
from meiva_meta_harness.harness.claude.transcript.window import transcript_path
from meiva_meta_harness.harness.session.evidence.record import RecordRow
from meiva_meta_harness.harness.session.transcript.drafts import InboundPart, SentInput
from meiva_meta_harness.harness.session.transcript.entries import (
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    TurnEnd,
)
from meiva_meta_harness.harness.session.transcript.projection import (
    LedgerTurn,
    Projector,
    TurnLedger,
)
from meiva_meta_harness.harness.session.transcript.record_file import (
    FileRow,
    RecordFile,
    normalized_stamp,
)

from .work_record import project_work_record

# meiva:link meiva_meta_harness/harness/docs/host-turn.md


class ClaudeHostRecordError(RuntimeError): ...


def cli_turn_id(session: str, prompt: str) -> str:
    """The provider turn identity of a turn the CLI ran by itself: its opening row's prompt id."""
    return key_uuid(f"meiva.claude-cli-turn.v1:{session}:{prompt}")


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


def _stop_message(stop: RecordRow, session_id: str, stop_id: str | None = None) -> str:
    message = stop.fields.get("message")
    _, entries = parse_row(ParseState(), stop.fields, line=stop.offset)
    if (
        (stop_id is not None and stop.fields.get("uuid") != stop_id)
        or stop.fields.get("sessionId") != session_id
        or not is_object_dict(message)
        or not isinstance(message_id := message.get("id"), str)
        or not any(isinstance(entry, TurnEnd) for entry in entries)
    ):
        raise ClaudeHostRecordError("Claude reply record has an unexpected closing row")
    return message_id


def _reply_text(
    rows: Sequence[RecordRow],
    *,
    session_id: str,
    origin: str,
    turn_id: str,
    message_id: str,
) -> str:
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
    session_id: str
    rows: tuple[FileRow, ...]
    record_rows: tuple[RecordRow, ...]
    record_rows_by_offset: Mapping[int, RecordRow]
    ledger: TurnLedger
    openings: Mapping[str, FileRow]
    failures: Mapping[str, str]


def load_claude_context(
    home: Path, workspace: Path, session_id: str, input_keys: Sequence[str]
) -> ClaudeRecordContext | None:
    path = transcript_path(home, workspace, session_id)
    if path is None:
        return None
    rows = RecordFile(path).rows_after(0).rows
    projector = Projector()
    for key in input_keys:
        projector.register(
            SentInput(key=key, wire_id=key_uuid(key), text="", parts=(InboundPart(key, ""),))
        )
    state = ParseState()
    entries: list[AnyEntry] = []
    openings: dict[str, FileRow] = {}
    failures: dict[str, str] = {}
    current: str | None = None
    for row in rows:
        state, parsed = parse_row(state, row.row, line=row.offset)
        entries.extend(parsed)
        for entry in parsed:
            if isinstance(entry, HumanInput) and not entry.joined_running_turn:
                name = entry.turn if isinstance(entry.turn, str) else f"{entry.record}:{entry.key}"
                current = name
                _ = openings.setdefault(name, row)
            elif isinstance(entry, Failure) and current is not None:
                failures[current] = entry.message
    ledger = TurnLedger().fold(projector.feed(entries, release_held=True))
    record_rows = tuple(RecordRow(row.offset, row.end, row.row) for row in rows)
    return ClaudeRecordContext(
        session_id,
        rows,
        record_rows,
        {row.offset: row for row in record_rows},
        ledger,
        openings,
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
            if claude_turn_identity(context.session_id, turn) == turn_id:
                return turn
        except ClaudeHostRecordError:
            continue
    raise ClaudeHostRecordError("Claude record has no such turn")


@dataclass(frozen=True, slots=True)
class _ClaudeTurnView:
    opening: FileRow
    rows: tuple[RecordRow, ...]
    message_id: str


def _claude_turn_view(context: ClaudeRecordContext, turn: LedgerTurn) -> _ClaudeTurnView:
    opening = context.openings.get(turn.turn)
    if opening is None:
        raise ClaudeHostRecordError("Claude record turn has no opening row")
    stop, stop_id = _closing_row(
        context.record_rows,
        turn.closed_at,
        context.session_id,
        None,
        context.record_rows_by_offset,
    )
    if turn.origin is not TurnOrigin.HARNESS and (
        not turn.inputs or opening.row.get("uuid") != key_uuid(turn.inputs[0])
    ):
        raise ClaudeHostRecordError("Claude record does not prove this turn's input")
    rows = tuple(
        RecordRow(row.offset, row.end, row.row)
        for row in context.rows
        if opening.offset <= row.offset <= stop.offset
    )
    if not rows:
        raise ClaudeHostRecordError("Claude turn record span is empty")
    return _ClaudeTurnView(opening, rows, _stop_message(stop, context.session_id, stop_id))


def _claude_reply_text(
    context: ClaudeRecordContext, turn: LedgerTurn, view: _ClaudeTurnView
) -> str:
    return _reply_text(
        view.rows,
        session_id=context.session_id,
        origin="harness" if turn.origin is TurnOrigin.HARNESS else "input",
        turn_id=claude_turn_identity(context.session_id, turn),
        message_id=view.message_id,
    )


def read_claude_turn_reply(context: ClaudeRecordContext, provider_turn_id: str) -> str:
    turn = claude_turn_for_identity(context, provider_turn_id)
    return _claude_reply_text(context, turn, _claude_turn_view(context, turn))


def read_claude_turn_input_timestamp(
    context: ClaudeRecordContext, provider_turn_id: str, input_key: str
) -> str | None:
    turn = claude_turn_for_identity(context, provider_turn_id)
    if input_key not in turn.inputs:
        return None
    opening = context.openings.get(turn.turn)
    raw = None if opening is None else opening.row.get("timestamp")
    return raw if isinstance(raw, str) else None


def read_claude_turn_call_rows(
    context: ClaudeRecordContext, provider_turn_id: str
) -> tuple[RecordRow, ...]:
    turn = claude_turn_for_identity(context, provider_turn_id)
    view = _claude_turn_view(context, turn)
    return tuple(
        row
        for row in view.rows
        if row.fields.get("sessionId") == context.session_id
        and row.fields.get("isSidechain") is False
    )


def read_claude_turn_reply_with_work(
    context: ClaudeRecordContext,
    provider_turn_id: str,
    input_key: str | None,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    turn = claude_turn_for_identity(context, provider_turn_id)
    if input_key is not None and input_key not in turn.inputs:
        return None
    view = _claude_turn_view(context, turn)
    return public_text(_claude_reply_text(context, turn, view)), project_work_record(
        "claude_code",
        None if turn.origin is TurnOrigin.HARNESS else turn.inputs[0],
        tuple(
            row
            for row in view.rows
            if row.fields.get("sessionId") == context.session_id
            and row.fields.get("isSidechain") is False
        ),
        input_keys=turn.inputs,
    )


def _claude_observation(
    context: ClaudeRecordContext,
    turn: LedgerTurn,
    origin: Literal["input", "harness"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    opening = context.openings.get(turn.turn)
    closing = (
        context.record_rows_by_offset.get(turn.closed_at) if turn.closed_at is not None else None
    )
    if status is ProjectedTurnStatus.COMPLETED:
        _ = _claude_turn_view(context, turn)
    failure_reason = (
        ProjectedTurnFailure.PROVIDER_FAILED
        if status is ProjectedTurnStatus.FAILED
        else ProjectedTurnFailure.INTERRUPTED
        if status is ProjectedTurnStatus.INTERRUPTED
        else None
    )
    detail = context.failures.get(turn.turn) if failure_reason is not None else None
    return TurnObservation(
        ProjectedTurnResult(
            harness="claude_code",
            session_id=context.session_id,
            provider_turn_id=claude_turn_identity(context.session_id, turn),
        ),
        status,
        turn.inputs,
        origin,
        normalized_stamp(None if opening is None else opening.row.get("timestamp"), "started_at"),
        normalized_stamp(None if closing is None else closing.fields.get("timestamp"), "ended_at"),
        failure_reason,
        detail if status is ProjectedTurnStatus.FAILED else None,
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
            "claude_code", session_id, "claude:record", f"{type(error).__name__}: {error}", now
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
