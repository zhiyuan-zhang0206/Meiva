from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness import TurnOrigin
from base.lm.harness.antigravity import sealed_command_completions
from base.lm.harness.antigravity.transcript import AgyLedgerTurn, agy_ledger
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    BoundInput,
    Ledger,
    SentInput,
    answers,
    input_ledger_signature,
    input_row_digest,
    inputs_path,
    load_ledger,
    resolve_inputs,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.projection import TurnLedger
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    normalized_stamp,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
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

from .agy_background_record import background_planners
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


def agy_input_ledger(path: Path) -> Ledger:
    ledger_path = inputs_path(path)
    _require_local_journal(ledger_path)
    return load_ledger(ledger_path, max_bytes=MAX_BLOCK_BYTES)


def _require_local_journal(path: Path) -> None:
    if path.resolve(strict=True) != path or path.stat().st_size > MAX_BLOCK_BYTES:
        raise AgyHostRecordError("Antigravity input journal is not locally verifiable")


def agy_sent_input(ledger: Ledger, input_key: str) -> SentInput:
    matches = [entry for entry in ledger.sent if entry.key == input_key]
    if len(matches) != 1 or input_key in ledger.dropped:
        raise AgyHostRecordError("Antigravity has no unique current input journal entry")
    return matches[0]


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
        and sent.min_offset <= start
        and answers(prompt.fields, sent)
    )


@dataclass(frozen=True, slots=True)
class AgyRecordAnalysis:
    path: Path
    rows: tuple[FileRow, ...]
    row_offsets: tuple[int, ...]
    rows_by_offset: Mapping[int, FileRow]
    session_id: str
    ledger: TurnLedger
    turns: tuple[AgyLedgerTurn, ...]
    turns_by_id: Mapping[str, AgyLedgerTurn]
    journal: _InputJournal
    live_stop_reasons: Mapping[str, AgyTerminalReason]

    def provider_status(self, turn: AgyLedgerTurn) -> HostProviderStatus | None:
        turn_id = _provider_turn_id(turn)
        if turn_id in self.live_stop_reasons:
            reason = self.live_stop_reasons[turn_id]
        elif not turn.planner_offsets:
            reason = None
        else:
            planner = self.rows_by_offset.get(turn.planner_offsets[-1])
            reason = None if planner is None else _record_stop_reason(planner.row)
        return agy_provider_status(reason)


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


@dataclass(frozen=True, slots=True)
class _InputJournal:
    sent_by_key: Mapping[str, SentInput]
    refs_by_key: Mapping[str, list[BoundInput]]
    error: OSError | AgyHostRecordError | None


def _read_input_journal(path: Path) -> tuple[Ledger, _InputJournal]:
    journal_error: OSError | AgyHostRecordError | None = None
    try:
        _require_local_journal(path)
    except (OSError, AgyHostRecordError) as error:
        journal_error = error
    # Binding retains the scan's historical attribution. Only a locally verified
    # journal can prove a completed foreground turn.
    ledger = load_ledger(path, max_bytes=MAX_BLOCK_BYTES if journal_error is None else None)
    counts = Counter(item.key for item in ledger.sent)
    dropped = frozenset(ledger.dropped)
    sent = {
        item.key: item for item in ledger.sent if counts[item.key] == 1 and item.key not in dropped
    }
    refs: dict[str, list[BoundInput]] = {}
    for item in ledger.bound_entries():
        refs.setdefault(item.key, []).append(item)
    return ledger, _InputJournal(sent, refs, journal_error)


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
    input_ledger, journal = _read_input_journal(inputs_path(path))
    bound = resolve_inputs(((row.offset, row.row) for row in raw_rows), input_ledger)
    rows = tuple(
        FileRow(
            row.offset,
            row.end,
            {**row.row, ROW_KEY: bound[row.offset]}
            if row.offset in bound
            else {key: value for key, value in row.row.items() if key != ROW_KEY},
        )
        for row in raw_rows
    )
    ledger_turns = agy_ledger(rows, input_keys)
    ledger = TurnLedger(tuple(item.turn for item in ledger_turns))
    return AgyRecordAnalysis(
        path,
        rows,
        tuple(row.offset for row in rows),
        {row.offset: row for row in rows},
        session_id,
        ledger,
        ledger_turns,
        {_provider_turn_id(turn): turn for turn in reversed(ledger_turns)},
        journal,
        {} if live_stop_reasons is None else dict(live_stop_reasons),
    )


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
    found = analysis.turns_by_id.get(turn_id)
    if found is not None:
        return found
    raise AgyHostRecordError("Antigravity record has no such turn")


def _span_rows(analysis: AgyRecordAnalysis, turn: AgyLedgerTurn) -> tuple[RecordRow, ...]:
    start = bisect_left(analysis.row_offsets, turn.start)
    end = bisect_left(analysis.row_offsets, turn.end, lo=start)
    return tuple(RecordRow(row.offset, row.end, row.row) for row in analysis.rows[start:end])


def _agy_span(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn
) -> tuple[tuple[RecordRow, ...], tuple[RecordRow, ...], tuple[RecordRow, ...]]:
    rows = _span_rows(analysis, turn)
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
    planners = tuple(row for row in relative if row.fields.get("type") == "PLANNER_RESPONSE")
    seen = tuple(row.offset + turn.start for row in planners)
    if not all(
        (
            seen == turn.planner_offsets,
            _foreground_rows(relative, planners, turn.start, turn.steered_offsets),
        )
    ):
        raise AgyHostRecordError("Antigravity turn does not name a complete foreground turn")
    return rows, relative, planners


def _agy_journal_valid(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn, rows: Sequence[RecordRow]
) -> None:
    journal = analysis.journal
    if journal.error is not None:
        raise journal.error
    absolute = {row.offset: row for row in rows}
    bindings = tuple(zip(turn.turn.inputs, (turn.start, *turn.steered_offsets), strict=True))
    for key, offset in bindings:
        sent = journal.sent_by_key.get(key)
        if sent is None:
            raise AgyHostRecordError("Antigravity has no unique current input journal entry")
        row = absolute[offset]
        refs = journal.refs_by_key.get(key, ())
        if (
            row.fields.get(ROW_KEY) != key
            or offset < sent.min_offset
            or not answers(row.fields, sent)
            or (
                refs
                and (
                    len(refs) != 1
                    or refs[0].offset != offset
                    or refs[0].row_digest != input_row_digest(row.fields)
                )
            )
        ):
            raise AgyHostRecordError("Antigravity input row does not match its journal")


def _agy_turn_view(
    analysis: AgyRecordAnalysis, turn: AgyLedgerTurn
) -> tuple[tuple[RecordRow, ...], tuple[RecordRow, ...], tuple[RecordRow, ...]]:
    if not turn.planner_offsets or turn.end <= turn.start:
        raise AgyHostRecordError("Antigravity projected turn has no provider planner evidence")
    if turn.turn.origin is TurnOrigin.HARNESS:
        rows = _span_rows(analysis, turn)
        planners = background_planners(rows, turn.planner_offsets)
        if not planners:
            raise AgyHostRecordError("Antigravity background reply has no complete planner span")
        return rows, rows, planners
    if not turn.turn.inputs:
        raise AgyHostRecordError("Antigravity foreground turn has no bound input")
    rows, relative, planners = _agy_span(analysis, turn)
    _agy_journal_valid(analysis, turn, rows)
    return rows, relative, planners


def read_agy_turn_call_rows(
    analysis: AgyRecordAnalysis, provider_turn_id: str
) -> tuple[RecordRow, ...]:
    turn = agy_turn_for_identity(analysis, provider_turn_id)
    _, _, planners = _agy_turn_view(analysis, turn)
    if turn.turn.origin is TurnOrigin.HARNESS:
        return planners
    return tuple(
        RecordRow(turn.start + row.offset, turn.start + row.end, row.fields) for row in planners
    )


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
    input_key: str | None,
    *,
    project_reply: Callable[[tuple[str, ...]], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    turn = agy_turn_for_identity(analysis, provider_turn_id)
    if input_key is not None and input_key not in turn.turn.inputs:
        return None
    _, relative, planners = _agy_turn_view(analysis, turn)
    if turn.turn.origin is TurnOrigin.HARNESS:
        return project_reply(_planner_blocks(planners)), project_work_record(
            "antigravity", None, relative, settled_tools_only=True
        )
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
    origin = "harness" if turn.turn.origin is TurnOrigin.HARNESS else "input"
    if (origin == "harness" and not turn.planner_offsets) or (
        origin == "input" and not turn.turn.inputs
    ):
        return None
    if status is ProjectedTurnStatus.COMPLETED:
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
            provider_status=analysis.provider_status(turn),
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
