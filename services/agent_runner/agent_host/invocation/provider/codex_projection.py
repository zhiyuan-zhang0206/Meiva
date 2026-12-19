from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal

import zstandard

from base.host.boundary.json_values import is_object_dict
from base.lm.harness import TurnOrigin
from base.lm.harness.codex.transcript.output_evidence import codex_record_input_keys
from base.lm.harness.codex.transcript.rollout import parse_rollout
from base.lm.harness.codex.transcript.window import compressed_file
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
from base.lm.harness.session.transcript.entries import MAIN_RECORD, Failure
from base.lm.harness.session.transcript.projection import (
    LedgerStatus,
    LedgerTurn,
    Projector,
    TurnLedger,
)
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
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

from .codex_record import (
    MAX_RECOVERY_BYTES,
    CodexHostRecord,
    CodexHostRecordError,
    canonical_rollout_path,
    open_rollout,
    plain_rollout_path,
    read_rollout_rows,
    read_session_header,
    stopped_payload,
    verify_codex_turn,
)


@dataclass(frozen=True, slots=True)
class CodexRecordContext:
    path: Path
    raw: bytes
    rows: tuple[RecordRow, ...]
    header: bytes
    header_rows: tuple[RecordRow, ...]
    offsets: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class CodexRecordAnalysis:
    context: CodexRecordContext
    session_id: str
    ledger: TurnLedger
    starts: Mapping[str, RecordRow]
    stops: Mapping[str, tuple[RecordRow, ...]]
    timestamps: Mapping[str, tuple[object, object]]
    failures: Mapping[str, str]


def _session_header(data: bytes, session_id: str) -> bytes:
    end = data.find(b"\n")
    if end < 0:
        raise CodexHostRecordError("Codex rollout has no session header")
    header = data[: end + 1]
    _ = read_session_header(BytesIO(header), session_id)
    return header


def load_codex_context(home: Path, session_id: str) -> CodexRecordContext | None:
    plain = plain_rollout_path(home, session_id)
    if plain is not None:
        with open_rollout(plain) as (stream, opened):
            if opened.st_size > MAX_RECOVERY_BYTES:
                raise CodexHostRecordError("Codex rollout exceeds its read budget")
            _ = stream.seek(0)
            data = stream.read(opened.st_size)
            if len(data) != opened.st_size:
                raise CodexHostRecordError("Codex rollout was truncated")
        path = plain
    else:
        archive = canonical_rollout_path(compressed_file({"CODEX_HOME": str(home)}, session_id))
        if archive is None:
            return None
        try:
            with (
                open_rollout(archive) as (raw, _info),
                zstandard.ZstdDecompressor().stream_reader(
                    raw, read_across_frames=True, closefd=False
                ) as decompressed,
            ):
                data = decompressed.read(MAX_RECOVERY_BYTES + 1)
        except zstandard.ZstdError as error:
            raise CodexHostRecordError("Compressed Codex rollout cannot be decoded") from error
        if len(data) > MAX_RECOVERY_BYTES:
            raise CodexHostRecordError("Compressed Codex rollout exceeds its read budget")
        path = archive
    header = _session_header(data, session_id)
    rows = read_rollout_rows(data)
    header_rows = read_rollout_rows(header)
    return CodexRecordContext(
        path,
        data,
        rows,
        header,
        header_rows,
        tuple(row.offset for row in rows),
    )


def codex_ledger(rows: Sequence[RecordRow], input_keys: Sequence[str]) -> TurnLedger:
    projector = Projector()
    for key in input_keys:
        projector.register(SentInput(key=key, wire_id=key, text="", parts=(InboundPart(key, ""),)))
    entries = parse_rollout(
        ({**row.fields, "ordinal": row.offset} for row in rows), record=MAIN_RECORD
    )
    return TurnLedger().fold(projector.feed(entries, release_held=True))


def _row_timestamp(row: Mapping[str, object]) -> object:
    return row.get("timestamp")


_CAUSAL_EVENTS = ("task_started", "task_complete", "turn_aborted", "item_completed")


def _index_event(
    row: RecordRow,
) -> tuple[Mapping[str, object], str, str] | None:
    fields = row.fields
    if fields.get("type") != "event_msg":
        return None
    payload = fields.get("payload")
    if not is_object_dict(payload):
        return None
    kind = payload.get("type")
    if kind not in _CAUSAL_EVENTS:
        return None
    turn = payload.get("turn_id")
    if not isinstance(turn, str) or not turn:
        turn = payload.get("root_turn_id")
    if not isinstance(turn, str) or not turn:
        return None
    root = payload.get("root_turn_id")
    if isinstance(root, str) and root != turn:
        return None
    return payload, kind, turn


def _index_start(
    starts: dict[str, RecordRow], payload: Mapping[str, object], turn: str, row: RecordRow
) -> None:
    attribution = payload.get("turn_attribution")
    if is_object_dict(attribution) and attribution.get("parent_turn_id") is not None:
        return
    _ = starts.setdefault(turn, row)


def _index_time(
    timestamps: dict[str, list[object]],
    turn: str,
    kind: str,
    fields: Mapping[str, object],
) -> None:
    times = timestamps.setdefault(turn, [None, None])
    if kind in ("task_started", "item_completed") and times[0] is None:
        times[0] = _row_timestamp(fields)
    if kind in ("task_complete", "turn_aborted"):
        times[1] = _row_timestamp(fields)


def _turn_index(
    rows: Sequence[RecordRow],
) -> tuple[
    dict[str, RecordRow], dict[str, tuple[RecordRow, ...]], dict[str, tuple[object, object]]
]:
    starts: dict[str, RecordRow] = {}
    stops: dict[str, list[RecordRow]] = {}
    timestamps: dict[str, list[object]] = {}
    for row in rows:
        indexed = _index_event(row)
        if indexed is None:
            continue
        payload, kind, turn = indexed
        if kind == "task_started":
            _index_start(starts, payload, turn, row)
        if kind == "task_complete" and stopped_payload(row, turn) is not None:
            stops.setdefault(turn, []).append(row)
        _index_time(timestamps, turn, kind, row.fields)
    return (
        starts,
        {turn: tuple(items) for turn, items in stops.items()},
        {turn: (times[0], times[1]) for turn, times in timestamps.items()},
    )


def analyze_codex_record(
    home: Path, session_id: str, input_keys: Sequence[str]
) -> CodexRecordAnalysis | None:
    context = load_codex_context(home, session_id)
    if context is None:
        return None
    ledger = codex_ledger(context.rows, input_keys)
    entries = parse_rollout(
        ({**row.fields, "ordinal": row.offset} for row in context.rows), record=MAIN_RECORD
    )
    failures = {
        entry.turn: entry.message
        for entry in entries
        if isinstance(entry, Failure) and isinstance(entry.turn, str) and entry.message
    }
    starts, stops, timestamps = _turn_index(context.rows)
    return CodexRecordAnalysis(context, session_id, ledger, starts, stops, timestamps, failures)


def codex_turn_for_identity(analysis: CodexRecordAnalysis, turn_id: str) -> LedgerTurn:
    for turn in analysis.ledger.turns:
        if turn.turn == turn_id:
            return turn
    raise CodexHostRecordError("Codex record has no such turn")


def codex_turn_evidence(
    analysis: CodexRecordAnalysis, turn_id: str, input_keys: Sequence[str]
) -> CodexHostRecord:
    context = analysis.context
    stop_rows = analysis.stops.get(turn_id, ())
    if len(stop_rows) != 1:
        raise CodexHostRecordError("Codex rollout has no unique stop for the submitted turn")
    stop = stop_rows[0]
    start_row = analysis.starts.get(turn_id)
    if start_row is None:
        raise CodexHostRecordError("Codex rollout turn has no leading start")
    start, end = start_row.offset, stop.end
    if not 0 < end - start <= MAX_BLOCK_BYTES or start < len(context.header):
        raise CodexHostRecordError("Codex turn record span is outside its read budget")
    first = bisect_left(context.offsets, start)
    last = bisect_right(context.offsets, stop.offset)
    stopped = context.rows[first:last]
    if not stopped or not input_keys:
        raise CodexHostRecordError("Codex record does not describe this completed input turn")
    recorded = codex_record_input_keys(stopped, turn_id, input_keys[0], tuple(input_keys))
    if recorded is None:
        raise CodexHostRecordError("Codex record input keys do not match the turn")
    verify_codex_turn(
        (*context.header_rows, *stopped),
        analysis.session_id,
        turn_id,
        recorded[0],
        recorded,
    )
    data = context.raw[start:end]
    if len(data) != end - start:
        raise CodexHostRecordError("Codex rollout ended before its closing row")
    return CodexHostRecord(
        session_id=analysis.session_id,
        turn_id=turn_id,
        input_key=recorded[0],
        input_keys=recorded if len(recorded) > 1 else (),
        start=start,
        end=end,
        digest=sha256(data).hexdigest(),
        header_digest=sha256(context.header).hexdigest(),
    )


def _normalized_stamp(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Invalid {name} timestamp")
    parsed = stamp_of(value)
    if parsed is None:
        raise ValueError(f"Invalid {name} timestamp")
    return parsed.astimezone(UTC).isoformat()


def _codex_observation(
    analysis: CodexRecordAnalysis,
    turn: LedgerTurn,
    *,
    origin: Literal["input", "cli"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    start_raw, end_raw = analysis.timestamps.get(turn.turn, (None, None))
    started_at = _normalized_stamp(start_raw, "started_at")
    ended_at = _normalized_stamp(end_raw, "ended_at")
    if status is ProjectedTurnStatus.COMPLETED:
        if turn.inputs:
            _ = codex_turn_evidence(analysis, turn.turn, turn.inputs)
        elif len(analysis.stops.get(turn.turn, ())) != 1:
            raise CodexHostRecordError("Codex rollout has no unique stop for the submitted turn")
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    if status is ProjectedTurnStatus.FAILED:
        failure_reason = ProjectedTurnFailure.PROVIDER_FAILED
        failure_detail = analysis.failures.get(turn.turn)
    elif status is ProjectedTurnStatus.INTERRUPTED:
        failure_reason = ProjectedTurnFailure.INTERRUPTED
    result = ProjectedTurnResult(
        harness="codex", session_id=analysis.session_id, provider_turn_id=turn.turn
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


def scan_codex_record(
    home: Path,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    try:
        analysis = analyze_codex_record(home, session_id, input_keys)
        if analysis is None:
            return RecordScan()
        settled = analysis.ledger.settled(writer_alive=writer_alive)
    except (CodexHostRecordError, OSError, TypeError, ValueError, zstandard.ZstdError) as error:
        return RecordScan(
            gaps=(
                projection_gap(
                    "codex",
                    session_id,
                    f"codex:record:{session_id}",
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
        if origin == "cli" and not turn.inputs and turn.turn not in analysis.starts:
            continue
        try:
            turns.append(
                _codex_observation(
                    analysis,
                    turn,
                    origin=origin,
                    status=_codex_status(turn.status),
                )
            )
        except (CodexHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "codex",
                    session_id,
                    f"codex:turn:{turn.turn}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))


def _codex_status(status: LedgerStatus) -> ProjectedTurnStatus:
    match status:
        case LedgerStatus.COMPLETED:
            return ProjectedTurnStatus.COMPLETED
        case LedgerStatus.FAILED:
            return ProjectedTurnStatus.FAILED
        case LedgerStatus.INTERRUPTED:
            return ProjectedTurnStatus.INTERRUPTED
        case LedgerStatus.OPEN:
            raise CodexHostRecordError("An open Codex turn is not projected")
