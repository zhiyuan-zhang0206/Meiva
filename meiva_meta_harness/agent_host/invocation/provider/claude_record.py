from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import TurnOrigin
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.claude.transcript.window import transcript_path
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
from base.lm.harness.session.transcript.entries import (
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    TurnEnd,
)
from base.lm.harness.session.transcript.projection import (
    LedgerTurn,
    Projector,
    TurnLedger,
)
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    RecordFile,
    normalized_stamp,
)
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
    record_rows: tuple[RecordRow, ...]
    row_offsets: tuple[int, ...]
    record_rows_by_offset: Mapping[int, RecordRow]
    ledger: TurnLedger
    turns_by_id: Mapping[str, LedgerTurn]
    last_blocks: Mapping[str, RecordRow]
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
    return _indexed_context(session_id, rows, ledger, openings, failures)


def _indexed_context(
    session_id: str,
    rows: Sequence[FileRow],
    ledger: TurnLedger,
    openings: Mapping[str, FileRow],
    failures: Mapping[str, str],
) -> ClaudeRecordContext:
    record_rows = tuple(RecordRow(row.offset, row.end, row.row) for row in rows)
    return ClaudeRecordContext(
        session_id,
        record_rows,
        tuple(row.offset for row in record_rows),
        {row.offset: row for row in record_rows},
        ledger,
        {
            claude_turn_identity(session_id, turn): turn
            for turn in reversed(ledger.turns)
            if turn.origin is TurnOrigin.HARNESS or turn.inputs
        },
        {
            message: row
            for row in record_rows
            if row.fields.get("isSidechain") is False
            and (message := _assistant_message(row.fields)) is not None
        },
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
    turn = context.turns_by_id.get(turn_id)
    if turn is not None:
        return turn
    raise ClaudeHostRecordError("Claude record has no such turn")


@dataclass(frozen=True, slots=True)
class _ClaudeTurnView:
    opening: FileRow
    rows: tuple[RecordRow, ...]
    message_id: str


def _closing_row(context: ClaudeRecordContext, closed_at: int | None) -> tuple[RecordRow, str]:
    stop = None if closed_at is None else context.record_rows_by_offset.get(closed_at)
    if stop is None:
        raise ClaudeHostRecordError("Claude closing row has no identity")
    # The CLI writes one row per model message block, each with the stop reason.
    # Include the last block so the closing message's text is inside the proved span.
    message = _assistant_message(stop.fields)
    last = None if message is None else context.last_blocks.get(message)
    if last is not None and last.offset >= stop.offset:
        stop = last
    uuid = stop.fields.get("uuid")
    if not isinstance(uuid, str) or not uuid or not _ends_turn(stop, context.session_id):
        raise ClaudeHostRecordError("Claude closing row has no identity")
    return stop, uuid


def _claude_turn_view(context: ClaudeRecordContext, turn: LedgerTurn) -> _ClaudeTurnView:
    opening = context.openings.get(turn.turn)
    if opening is None:
        raise ClaudeHostRecordError("Claude record turn has no opening row")
    stop, stop_id = _closing_row(context, turn.closed_at)
    if turn.origin is not TurnOrigin.HARNESS and (
        not turn.inputs or opening.row.get("uuid") != key_uuid(turn.inputs[0])
    ):
        raise ClaudeHostRecordError("Claude record does not prove this turn's input")
    start_index = bisect_left(context.row_offsets, opening.offset)
    end_index = bisect_right(context.row_offsets, stop.offset, lo=start_index)
    rows = context.record_rows[start_index:end_index]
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
