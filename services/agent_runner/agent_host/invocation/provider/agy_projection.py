from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from base.lm.harness.antigravity.transcript import (
    ParseState,
    parse_row,
)
from base.lm.harness.antigravity.transcript import (
    wire_id as agy_wire_id,
)
from base.lm.harness.antigravity.transcript.input_store import (
    Ledger,
    answers,
    bind_inputs,
    input_row_digest,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import RecordRow, jsonl_rows
from base.lm.harness.session.transcript.entries import Failure, HumanInput, Notice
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

from .agy_record import (
    AgyHostRecord,
    AgyHostRecordError,
    AgyTerminalReason,
    agy_input_ledger,
    agy_sent_input,
    has_agy_current_bound_input,
    read_agy_record_span,
    read_agy_reply_blocks,
)


@dataclass(frozen=True, slots=True)
class AgyRecordContext:
    home: Path
    path: Path
    rows: tuple[FileRow, ...]
    input_keys: tuple[str, ...]


@dataclass(slots=True)
class AgyTurn:
    origin: Literal["input", "cli"]
    start: int
    input_keys: list[str] = field(default_factory=list)
    steered_offsets: list[int] = field(default_factory=list)
    planner_offsets: list[int] = field(default_factory=list)
    last_planner: FileRow | None = None
    started_raw: object = None
    ended_raw: object = None
    failure_detail: str | None = None
    last_kind: str | None = None

    def add(
        self,
        frame: FileRow,
        *,
        key: str | None = None,
        steered: bool = False,
        kind: str | None = None,
    ) -> None:
        if self.started_raw is None:
            self.started_raw = _raw_timestamp(frame.row)
        raw = _raw_timestamp(frame.row)
        if raw is not None:
            self.ended_raw = raw
        kind_value = kind if kind is not None else frame.row.get("type")
        self.last_kind = kind_value if isinstance(kind_value, str) else None
        if steered:
            self.steered_offsets.append(frame.offset)
        if key is not None:
            self.input_keys.append(key)
        if frame.row.get("type") == "PLANNER_RESPONSE":
            self.planner_offsets.append(frame.offset)
            self.last_planner = frame

    @property
    def turn_id(self) -> str:
        if self.origin == "cli":
            return f"agy-background:{self.start}"
        offset = self.planner_offsets[-1] if self.planner_offsets else self.start
        return f"agy:{offset}"

    @property
    def end(self) -> int:
        return self.last_planner.end if self.last_planner is not None else self.start

    def terminal(self) -> Literal["completed", "failed"] | None:
        last = self.last_planner
        if last is not None:
            status = last.row.get("status")
            if status in ("ERROR", "INVALID", "FAILED", "CANCELED", "CANCELLED"):
                return "failed"
            if status == "DONE" and not last.row.get("tool_calls"):
                return "completed"
        if self.last_kind == "ERROR_MESSAGE":
            return "failed"
        return None


def _raw_timestamp(row: Mapping[str, object]) -> object:
    for key in ("created_at", "timestamp"):
        if key in row:
            return row.get(key)
    return None


@dataclass(frozen=True, slots=True)
class AgyRecordAnalysis:
    context: AgyRecordContext
    session_id: str
    turns: tuple[AgyTurn, ...]


def _row_entries(state: ParseState, row: FileRow) -> tuple[ParseState, tuple[object, ...]]:
    next_state, entries = parse_row(state, row.row, offset=row.offset)
    return next_state, entries


def _known_wires(input_keys: Sequence[str]) -> dict[str, str]:
    return {agy_wire_id(key): key for key in input_keys}


class AgyTurnBuilder:
    def __init__(self, input_keys: Sequence[str]) -> None:
        self._wires = _known_wires(input_keys)
        self._turns: list[AgyTurn] = []
        self._current: AgyTurn | None = None

    def observe(self, row: FileRow, entries: Sequence[object]) -> None:
        human = next((entry for entry in entries if isinstance(entry, HumanInput)), None)
        notice = next((entry for entry in entries if isinstance(entry, Notice)), None)
        failure = next((entry for entry in entries if isinstance(entry, Failure)), None)
        if human is not None:
            self._human(row, human)
            return
        if notice is not None:
            self._notice(row)
            return
        if self._current is None:
            return
        self._current.add(row)
        if failure is not None:
            self._current.failure_detail = failure.message

    def _human(self, row: FileRow, entry: HumanInput) -> None:
        key = self._wires.get(entry.wire_id) if isinstance(entry.wire_id, str) else None
        current = self._current
        if (
            key is not None
            and current is not None
            and current.origin == "input"
            and current.terminal() is None
        ):
            current.add(row, key=key, steered=True)
            return
        self._close()
        self._current = AgyTurn("input", row.offset)
        self._current.add(row, key=key)

    def _notice(self, row: FileRow) -> None:
        current = self._current
        if current is not None and current.terminal() is None:
            current.add(row)
            return
        self._close()
        self._current = AgyTurn("cli", row.offset)
        self._current.add(row)

    def _close(self) -> None:
        if self._current is not None:
            self._turns.append(self._current)
            self._current = None

    def finish(self) -> tuple[AgyTurn, ...]:
        self._close()
        return tuple(self._turns)


def analyze_agy_record(
    home: Path, session_id: str, input_keys: Sequence[str]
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
    context = AgyRecordContext(home, path, rows, tuple(input_keys))
    state = ParseState()
    builder = AgyTurnBuilder(input_keys)
    for row in rows:
        state, entries = _row_entries(state, row)
        builder.observe(row, entries)
    return AgyRecordAnalysis(context, session_id, builder.finish())


def agy_turn_for_identity(analysis: AgyRecordAnalysis, turn_id: str) -> AgyTurn:
    match = next((turn for turn in analysis.turns if turn.turn_id == turn_id), None)
    if match is None:
        raise AgyHostRecordError("Antigravity record has no such turn")
    return match


def _stop_reason(turn: AgyTurn) -> AgyTerminalReason:
    row: Mapping[str, object] = {} if turn.last_planner is None else turn.last_planner.row
    raw = row.get("stop_reason")
    if raw is None:
        raw = row.get("stopReason")
    if raw is None:
        raw = row.get("finish_reason")
    if raw is None:
        return "end_turn"
    match raw:
        case "end_turn":
            return "end_turn"
        case "refusal":
            return "refusal"
        case "max_tokens":
            return "max_tokens"
        case "max_turn_requests":
            return "max_turn_requests"
        case "permission_denied":
            return "permission_denied"
        case _:
            raise AgyHostRecordError("Antigravity record has an invalid stop reason")


def _verify_turn_ledger(
    path: Path,
    rows: Sequence[RecordRow],
    turn: AgyTurn,
    input_keys: Sequence[str],
) -> None:
    ledger = agy_input_ledger(path)
    if not (ledger.sent or ledger.bound or ledger.locations):
        return
    if not input_keys or not rows:
        raise AgyHostRecordError("Antigravity turn has no attributed input")
    if not has_agy_current_bound_input(path, turn.start, rows[0], input_keys[0]):
        raise AgyHostRecordError("Antigravity input row does not match its journal")
    by_offset = {turn.start + row.offset: row for row in rows}
    for key, offset in zip(input_keys[1:], turn.steered_offsets, strict=True):
        _verify_steered_input(ledger, by_offset, key, offset)


def _verify_steered_input(
    ledger: Ledger,
    by_offset: Mapping[int, RecordRow],
    key: str,
    offset: int,
) -> None:
    entry = agy_sent_input(ledger, key)
    bound = next(
        (item for item in ledger.bound_entries() if item.key == key and item.offset == offset),
        None,
    )
    row = by_offset.get(offset)
    if bound is None or row is None:
        raise AgyHostRecordError("Antigravity steered input does not match its journal")
    digest_matches = bound.row_digest is None or bound.row_digest == input_row_digest(row.fields)
    if (
        offset < entry.min_offset
        or ledger.bound.get(offset) != key
        or not digest_matches
        or not answers(row.fields, entry)
    ):
        raise AgyHostRecordError("Antigravity steered input does not match its journal")


def agy_evidence(
    analysis: AgyRecordAnalysis,
    turn: AgyTurn,
    input_keys: Sequence[str],
) -> AgyHostRecord:
    if turn.origin != "input" or not turn.planner_offsets or not turn.input_keys:
        raise AgyHostRecordError("Antigravity projected turn has no native planner evidence")
    start, end = turn.start, turn.end
    if not 0 < end - start <= MAX_BLOCK_BYTES:
        raise AgyHostRecordError("Antigravity turn record span exceeds its read budget")
    span = read_agy_record_span(analysis.context.path, start, end)
    rows = jsonl_rows(span)
    if isinstance(rows, Indeterminate) or not rows:
        raise AgyHostRecordError("Antigravity record projection is unreadable or unsealed")
    steered = tuple(turn.steered_offsets)
    evidence = AgyHostRecord(
        version=3 if steered else 2,
        steered_offsets=steered,
        session_id=analysis.session_id,
        turn_id=turn.turn_id,
        start=start,
        end=end,
        digest=sha256(span).hexdigest(),
        planner_offsets=tuple(turn.planner_offsets),
        stop_reason=_stop_reason(turn),
    )
    _ = read_agy_reply_blocks(analysis.context.home, evidence)
    _verify_turn_ledger(analysis.context.path, rows, turn, input_keys)
    return evidence


def _normalized_stamp(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Invalid {name} timestamp")
    parsed = stamp_of(value)
    if parsed is None:
        raise ValueError(f"Invalid {name} timestamp")
    return parsed.astimezone(UTC).isoformat()


def _agy_observation(analysis: AgyRecordAnalysis, turn: AgyTurn) -> TurnObservation | None:
    if turn.origin == "cli" and not turn.planner_offsets:
        return None
    if turn.origin == "input" and not turn.input_keys:
        return None
    terminal = turn.terminal()
    if terminal is None:
        return None
    status = (
        ProjectedTurnStatus.COMPLETED if terminal == "completed" else ProjectedTurnStatus.FAILED
    )
    started_at = _normalized_stamp(turn.started_raw, "started_at")
    ended_at = _normalized_stamp(turn.ended_raw, "ended_at")
    if status is ProjectedTurnStatus.COMPLETED and turn.origin == "input":
        _ = agy_evidence(analysis, turn, turn.input_keys)
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    if status is ProjectedTurnStatus.FAILED:
        failure_reason = ProjectedTurnFailure.PROVIDER_FAILED
        failure_detail = turn.failure_detail
    result = ProjectedTurnResult(
        harness="antigravity",
        session_id=analysis.session_id,
        provider_turn_id=turn.turn_id,
    )
    return TurnObservation(
        result,
        status,
        tuple(turn.input_keys),
        turn.origin,
        started_at,
        ended_at,
        failure_reason,
        failure_detail,
    )


def scan_agy_record(
    home: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    try:
        analysis = analyze_agy_record(home, session_id, input_keys)
        if analysis is None:
            return RecordScan()
    except (AgyHostRecordError, OSError, TypeError, ValueError) as error:
        return RecordScan(
            gaps=(
                projection_gap(
                    "antigravity",
                    session_id,
                    f"agy:record:{session_id}",
                    f"{type(error).__name__}: {error}",
                    now,
                ),
            )
        )
    turns: list[TurnObservation] = []
    for turn in analysis.turns:
        try:
            terminal = turn.terminal()
            if terminal is None:
                if writer_alive:
                    continue
                observed = _interrupted_agy_observation(analysis, turn)
            else:
                observed = _agy_observation(analysis, turn)
            if observed is None:
                continue
            turns.append(observed)
        except (AgyHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "antigravity",
                    session_id,
                    f"agy:turn:{turn.turn_id}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))


def _interrupted_agy_observation(
    analysis: AgyRecordAnalysis, turn: AgyTurn
) -> TurnObservation | None:
    if turn.origin == "cli" and not turn.planner_offsets:
        return None
    if turn.origin == "input" and not turn.input_keys:
        return None
    started_at = _normalized_stamp(turn.started_raw, "started_at")
    ended_at = _normalized_stamp(turn.ended_raw, "ended_at")
    result = ProjectedTurnResult(
        harness="antigravity",
        session_id=analysis.session_id,
        provider_turn_id=turn.turn_id,
    )
    return TurnObservation(
        result,
        ProjectedTurnStatus.INTERRUPTED,
        tuple(turn.input_keys),
        turn.origin,
        started_at,
        ended_at,
        ProjectedTurnFailure.INTERRUPTED,
    )
