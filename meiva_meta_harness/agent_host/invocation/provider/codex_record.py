from __future__ import annotations

import json
import os
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO, Literal, NamedTuple

import zstandard

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import TurnOrigin
from base.lm.harness.codex.transcript.rollout import RolloutReader
from base.lm.harness.codex.transcript.window import compressed_file, session_file
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import (
    RecordRow,
    file_signature,
    jsonl_rows,
)
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AgentText,
    AnyEntry,
    Failure,
    HumanInput,
    Reasoning,
    TokenUsage,
    ToolCall,
)
from base.lm.harness.session.transcript.projection import (
    LedgerTurn,
    TurnLedger,
)
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    normalized_stamp,
)
from base.lm.system_note import window_note_key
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

from .record_reading import (
    FollowedRecord,
    RecordChangedError,
    Span,
    SpanRows,
    TurnReading,
    file_span,
    follow_record,
)
from .work_record import project_work_record

# meiva:link base/lm/harness/docs/host-turn.md

MAX_RECOVERY_BYTES = 128 * 1024 * 1024


class CodexHostRecordError(RuntimeError): ...


def canonical_rollout_path(path: Path | None) -> Path | None:
    if path is not None and path.resolve() != path:
        raise CodexHostRecordError("Codex rollout is not at its canonical provider path")
    return path


def plain_rollout_path(home: Path, session_id: str) -> Path | None:
    return canonical_rollout_path(session_file(home, session_id))


@contextmanager
def open_rollout(path: Path) -> Generator[tuple[BinaryIO, os.stat_result]]:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as raw:
        opened = os.fstat(fd)
        if not S_ISREG(opened.st_mode):
            raise CodexHostRecordError("Codex rollout is not a regular file")
        yield raw, opened
        after = os.fstat(fd)
        # Codex only appends, so what was read stays valid while the file grows.
        if after.st_size <= opened.st_size and file_signature(opened) != file_signature(after):
            raise CodexHostRecordError("Codex rollout changed while reading")


def read_session_header(stream: BinaryIO, session_id: str) -> bytes:
    data = stream.readline(MAX_BLOCK_BYTES + 1)
    if len(data) > MAX_BLOCK_BYTES:
        raise CodexHostRecordError("Codex rollout header exceeds its read budget")
    row = read_rollout_rows(data)[0].fields
    payload = row.get("payload")
    if (
        row.get("type") != "session_meta"
        or not is_object_dict(payload)
        or payload.get("id") != session_id
    ):
        raise CodexHostRecordError("Codex rollout header names a different session")
    return data


def stopped_payload(row: RecordRow, turn_id: str) -> Mapping[str, object] | None:
    payload = row.fields.get("payload")
    if (
        row.fields.get("type") == "event_msg"
        and is_object_dict(payload)
        and payload.get("type") == "task_complete"
        and payload.get("turn_id") == payload.get("root_turn_id") == turn_id
    ):
        return payload
    return None


def read_rollout_rows(data: bytes, *, start: int = 0) -> tuple[RecordRow, ...]:
    rows = jsonl_rows(data)
    if isinstance(rows, Indeterminate) or not rows:
        raise CodexHostRecordError("Codex rollout has no complete record")
    if not start:
        return rows
    return tuple(RecordRow(start + row.offset, start + row.end, row.fields) for row in rows)


class _Bind(NamedTuple):
    """One completed user item: the turn it names, and what tells it from another item."""

    offset: int
    turn: object
    root: object
    named: bool
    item: bytes


class _TurnClaim(NamedTuple):
    """What a turn's rows were checked against."""

    span: Span
    inputs: tuple[str, ...]
    origin: TurnOrigin


@dataclass(frozen=True, slots=True)
class CodexRecordAnalysis:
    session_id: str
    rows: SpanRows
    header_end: int
    ledger: TurnLedger
    turns_by_id: Mapping[str, LedgerTurn]
    binds: Mapping[str, tuple[_Bind, ...]]
    starts: Mapping[str, Span]
    stops: Mapping[str, tuple[Span, ...]]
    timestamps: Mapping[str, tuple[object, object]]
    failures: Mapping[str, str]
    # Per turn, the claim its rows were checked against and the error that was found. The rows of a
    # turn are read once for this, not at every scan.
    checked: dict[str, tuple[_TurnClaim, str | None]]


class CodexRecordReader:
    """What the rows read so far say about the session's turns."""

    def __init__(self, session_id: str, keys: tuple[str, ...]) -> None:
        self._session = session_id
        self._turns = TurnReading(keys, lambda key: key)
        self._rollout = RolloutReader(MAIN_RECORD)
        self._header_end = 0
        self._first_input: dict[str, int] = {}
        self._first_work: dict[str, int] = {}
        self._binds: dict[str, list[_Bind]] = {}
        self._starts: dict[str, Span] = {}
        self._stops: dict[str, list[Span]] = {}
        self._timestamps: dict[str, list[object]] = {}
        self._failures: dict[str, str] = {}
        self._checked: dict[str, tuple[_TurnClaim, str | None]] = {}

    def extend(self, keys: tuple[str, ...]) -> bool:
        return self._turns.extend(keys)

    def take(self, start: int, data: bytes) -> None:
        if start == 0:
            self._header_end = len(read_session_header(BytesIO(data), self._session))
        entries: list[AnyEntry] = []
        for row in read_rollout_rows(data, start=start):
            entries.extend(self._rollout.read({**row.fields, "ordinal": row.offset}))
            self._note_bind(row)
            self._note_turn(row)
        for entry in entries:
            self._note_entry(entry)
        self._turns.take(entries)

    def _note_bind(self, row: RecordRow) -> None:
        observed = _user_item_event(row)
        if observed is None or not isinstance(key := observed[1].get("client_id"), str):
            return
        event, item = observed
        self._binds.setdefault(key, []).append(
            _Bind(
                row.offset,
                event.get("turn_id"),
                event.get("root_turn_id", event.get("turn_id")),
                isinstance(item.get("id"), str) and bool(item["id"]),
                sha256(json.dumps(item, sort_keys=True).encode()).digest(),
            )
        )

    def _note_turn(self, row: RecordRow) -> None:
        causal = _codex_causal(row)
        if causal is None:
            return
        payload, kind, turn = causal
        if kind == "task_started" and _parent_start(payload, turn):
            _ = self._starts.setdefault(turn, Span(row.offset, row.end))
        if kind == "task_complete" and stopped_payload(row, turn) is not None:
            self._stops.setdefault(turn, []).append(Span(row.offset, row.end))
        _index_time(self._timestamps, turn, kind, row.fields)

    def _note_entry(self, entry: AnyEntry) -> None:
        if not isinstance(entry.turn, str):
            return
        if isinstance(entry, HumanInput) and self._turns.ours(entry.wire_id):
            _ = self._first_input.setdefault(entry.turn, entry.order.seq)
        elif isinstance(entry, (AgentText, Reasoning, ToolCall, TokenUsage)):
            _ = self._first_work.setdefault(entry.turn, entry.order.seq)
        elif isinstance(entry, Failure) and entry.message:
            self._failures[entry.turn] = entry.message

    def _origin(self, turn: LedgerTurn) -> LedgerTurn:
        """A model span already active when its first host input arrives kept its own origin."""
        work, taken = self._first_work.get(turn.turn), self._first_input.get(turn.turn)
        if work is None or (taken is not None and taken <= work):
            return turn
        return replace(turn, origin=TurnOrigin.HARNESS)

    def analysis(self, rows: SpanRows) -> CodexRecordAnalysis:
        if not self._header_end:
            raise CodexHostRecordError("Codex rollout has no session header")
        ledger = self._turns.ledger()
        ledger = replace(ledger, turns=tuple(map(self._origin, ledger.turns)))
        return CodexRecordAnalysis(
            self._session,
            rows,
            self._header_end,
            ledger,
            {turn.turn: turn for turn in reversed(ledger.turns)},
            {key: tuple(binds) for key, binds in self._binds.items()},
            dict(self._starts),
            {turn: tuple(stops) for turn, stops in self._stops.items()},
            {turn: (times[0], times[1]) for turn, times in self._timestamps.items()},
            dict(self._failures),
            self._checked,
        )


type CodexReading = FollowedRecord[CodexRecordReader]


def _span_rows(start: int, data: bytes) -> tuple[RecordRow, ...]:
    return read_rollout_rows(data, start=start)


def _read_archive(path: Path, session_id: str, keys: tuple[str, ...]) -> CodexRecordAnalysis:
    """A compressed rollout is not written to again, so its reading is not kept."""
    try:
        with (
            open_rollout(path) as (raw, _info),
            zstandard.ZstdDecompressor().stream_reader(
                raw, read_across_frames=True, closefd=False
            ) as decompressed,
        ):
            data = decompressed.read(MAX_RECOVERY_BYTES + 1)
    except zstandard.ZstdError as error:
        raise CodexHostRecordError("Compressed Codex rollout cannot be decoded") from error
    if len(data) > MAX_RECOVERY_BYTES:
        raise CodexHostRecordError("Compressed Codex rollout exceeds its read budget")
    reader = CodexRecordReader(session_id, keys)
    reader.take(0, data)
    return reader.analysis(SpanRows(lambda span: data[span.offset : span.end], _span_rows))


def follow_codex_record(
    home: Path,
    session_id: str,
    input_keys: Sequence[str],
    held: CodexReading | None = None,
) -> tuple[CodexRecordAnalysis, CodexReading | None] | None:
    """The record as it is now, read on from `held` when that still fits it."""
    keys = tuple(dict.fromkeys(input_keys))
    plain = plain_rollout_path(home, session_id)
    if plain is None:
        archive = canonical_rollout_path(compressed_file(home, session_id))
        return None if archive is None else (_read_archive(archive, session_id, keys), None)
    with open_rollout(plain) as (stream, opened):
        if opened.st_size > MAX_RECOVERY_BYTES:
            raise CodexHostRecordError("Codex rollout exceeds its read budget")
        reading = follow_record(
            held, plain, stream, keys, lambda: CodexRecordReader(session_id, keys)
        )
    rows = SpanRows(file_span(plain, reading.mark.info), _span_rows)
    return reading.reader.analysis(rows), reading


def analyze_codex_record(
    home: Path, session_id: str, input_keys: Sequence[str]
) -> CodexRecordAnalysis | None:
    read = follow_codex_record(home, session_id, input_keys)
    return None if read is None else read[0]


def codex_record_signature(home: Path, session_id: str) -> tuple[int, ...] | None:
    try:
        path = plain_rollout_path(home, session_id) or canonical_rollout_path(
            compressed_file(home, session_id)
        )
        if path is None:
            return None
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _parent_start(event: Mapping[str, object], turn: str) -> bool:
    source = event.get("turn_attribution")
    return (
        event.get("root_turn_id") == turn
        and is_object_dict(source)
        and source.get("turn_id") == turn
        and source.get("root_turn_id") == turn
        and "parent_turn_id" in source
        and source["parent_turn_id"] is None
        and "turn_trigger" in source
        and source["turn_trigger"] is None
    )


def _user_item_event(
    row: RecordRow,
) -> tuple[Mapping[str, object], Mapping[str, object]] | None:
    event = row.fields.get("payload")
    if row.fields.get("type") != "event_msg" or not is_object_dict(event):
        return None
    item = event.get("item")
    if (
        event.get("type") == "item_completed"
        and is_object_dict(item)
        and item.get("type") == "UserMessage"
    ):
        return event, item
    return None


def _input_offset(binds: Sequence[_Bind], turn_id: str) -> int | None:
    """Where the input was completed; every row that names it must say the same."""
    for bind in binds:
        if not bind.turn == bind.root == turn_id or not bind.named or bind.item != binds[0].item:
            raise CodexHostRecordError("Codex input completed under an unexpected turn or item")
    return binds[0].offset if binds else None


def _codex_causal(row: RecordRow) -> tuple[Mapping[str, object], str, str] | None:
    fields = row.fields
    payload = fields.get("payload")
    if (
        fields.get("type") != "event_msg"
        or not is_object_dict(payload)
        or payload.get("type")
        not in ("task_started", "task_complete", "turn_aborted", "item_completed")
    ):
        return None
    turn = payload.get("turn_id") or payload.get("root_turn_id")
    root = payload.get("root_turn_id")
    if not isinstance(turn, str) or not turn or (isinstance(root, str) and root != turn):
        return None
    kind = payload.get("type")
    return payload, kind if isinstance(kind, str) else "", turn


def _index_time(
    timestamps: dict[str, list[object]], turn: str, kind: str, fields: Mapping[str, object]
) -> None:
    times = timestamps.setdefault(turn, [None, None])
    if kind in ("task_started", "item_completed") and times[0] is None:
        times[0] = fields.get("timestamp")
    if kind in ("task_complete", "turn_aborted"):
        times[1] = fields.get("timestamp")


def _validate_span_row(
    row: RecordRow, start: Span, *, session_id: str, provider_turn_id: str
) -> None:
    payload = row.fields.get("payload")
    if is_object_dict(payload) and payload.get("thread_id", session_id) != session_id:
        raise CodexHostRecordError("Codex turn span contains a different thread")
    causal = _codex_causal(row)
    if causal is None:
        return
    event, kind, turn_id = causal
    if turn_id == provider_turn_id:
        if kind == "task_started" and row.offset != start.offset:
            raise CodexHostRecordError("Codex rollout has more than one start for the same turn ID")
        return
    attribution = event.get("turn_attribution")
    if not is_object_dict(attribution) or attribution.get("parent_turn_id") != provider_turn_id:
        raise CodexHostRecordError("Codex turn span crosses a different parent turn")


def _codex_completed_turn(
    analysis: CodexRecordAnalysis, provider_turn_id: str
) -> tuple[LedgerTurn, _TurnClaim]:
    turn = analysis.turns_by_id.get(provider_turn_id)
    if turn is None:
        raise CodexHostRecordError("Codex record has no such turn")
    stops = analysis.stops.get(provider_turn_id, ())
    if len(stops) != 1:
        raise CodexHostRecordError("Codex rollout has no unique stop for the submitted turn")
    stop = stops[0]
    start = analysis.starts.get(provider_turn_id)
    if (
        start is None
        or not 0 < stop.end - start.offset <= MAX_BLOCK_BYTES
        or start.offset < analysis.header_end
    ):
        raise CodexHostRecordError("Codex turn record span is outside its read budget")
    claim = _TurnClaim(Span(start.offset, stop.end), turn.inputs, turn.origin)
    _check_turn_rows(analysis, turn.turn, claim)
    _validate_input_items(analysis, turn, start, stop)
    return turn, claim


def _check_turn_rows(analysis: CodexRecordAnalysis, turn_id: str, claim: _TurnClaim) -> None:
    known = analysis.checked.get(turn_id)
    if known is None or known[0] != claim:
        rows, error = analysis.rows.read(claim.span), None
        try:
            for row in rows:
                _validate_span_row(
                    row, claim.span, session_id=analysis.session_id, provider_turn_id=turn_id
                )
            if claim.origin is TurnOrigin.INPUT:
                _validate_owned_items(rows, claim.inputs)
        except CodexHostRecordError as found:
            error = str(found)
        known = analysis.checked[turn_id] = (claim, error)
    if known[1] is not None:
        raise CodexHostRecordError(known[1])


def _validate_owned_items(rows: Sequence[RecordRow], keys: tuple[str, ...]) -> None:
    if not keys:
        raise CodexHostRecordError("Codex input-origin turn has no submitted item")
    for row in rows:
        observed = _user_item_event(row)
        if observed is None:
            continue
        _, item = observed
        if item.get("client_id") in keys:
            continue
        blocks = item.get("content")
        if (
            is_object_list(blocks)
            and len(blocks) == 1
            and is_object_dict(block := blocks[0])
            and block.get("type") == "text"
            and isinstance(text := block.get("text"), str)
            and (note_key := window_note_key(keys[0], text)) is not None
            and item.get("client_id") == note_key
        ):
            continue
        raise CodexHostRecordError("Codex turn has an unknown submitted user item")


def _validate_input_items(
    analysis: CodexRecordAnalysis, turn: LedgerTurn, start: Span, stop: Span
) -> None:
    prior = start.offset
    for key in turn.inputs:
        taken = _input_offset(analysis.binds.get(key, ()), turn.turn)
        if taken is None or not prior < taken < stop.offset:
            raise CodexHostRecordError("Codex record input order does not match the turn")
        prior = taken


def _codex_reply_text(stop: RecordRow, turn_id: str) -> str:
    payload = stopped_payload(stop, turn_id)
    if payload is None:
        raise CodexHostRecordError("Codex rollout has an unexpected closing row")
    reply = payload.get("last_agent_message")
    if reply is None:
        return ""
    if not isinstance(reply, str):
        raise CodexHostRecordError("Codex closing row has an invalid reply body")
    return reply


def read_codex_turn_reply(analysis: CodexRecordAnalysis, provider_turn_id: str) -> str:
    _, claim = _codex_completed_turn(analysis, provider_turn_id)
    return _codex_reply_text(analysis.rows.read(claim.span)[-1], provider_turn_id)


def read_codex_turn_reply_with_work(
    analysis: CodexRecordAnalysis,
    provider_turn_id: str,
    input_key: str | None,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    turn = analysis.turns_by_id.get(provider_turn_id)
    if turn is None or (input_key is not None and input_key not in turn.inputs):
        return None
    _, claim = _codex_completed_turn(analysis, provider_turn_id)
    rows = analysis.rows.read(claim.span)
    return public_text(_codex_reply_text(rows[-1], provider_turn_id)), project_work_record(
        "codex",
        turn.inputs[0] if turn.origin is TurnOrigin.INPUT else None,
        rows,
        input_keys=turn.inputs,
    )


def _codex_observation(
    analysis: CodexRecordAnalysis,
    turn: LedgerTurn,
    origin: Literal["input", "harness"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    start_raw, end_raw = analysis.timestamps.get(turn.turn, (None, None))
    if status is ProjectedTurnStatus.COMPLETED:
        _ = _codex_completed_turn(analysis, turn.turn)
    reason = (
        ProjectedTurnFailure.PROVIDER_FAILED
        if status is ProjectedTurnStatus.FAILED
        else ProjectedTurnFailure.INTERRUPTED
        if status is ProjectedTurnStatus.INTERRUPTED
        else None
    )
    return TurnObservation(
        ProjectedTurnResult(
            harness="codex", session_id=analysis.session_id, provider_turn_id=turn.turn
        ),
        status,
        turn.inputs,
        origin,
        normalized_stamp(start_raw, "started_at"),
        normalized_stamp(end_raw, "ended_at"),
        reason,
        analysis.failures.get(turn.turn) if status is ProjectedTurnStatus.FAILED else None,
    )


def scan_codex_context(
    analysis: CodexRecordAnalysis, *, now: datetime, writer_alive: bool
) -> RecordScan:
    gaps: list[ProjectionGap] = []
    turns: list[TurnObservation] = []
    for turn in analysis.ledger.settled(writer_alive=writer_alive).turns:
        origin = "harness" if turn.origin is TurnOrigin.HARNESS else "input"
        status = projected_turn_status(turn.status)
        if status is None or (origin == "input" and not turn.inputs):
            continue
        if origin == "harness" and not turn.inputs and turn.turn not in analysis.starts:
            continue
        try:
            turns.append(_codex_observation(analysis, turn, origin, status))
        except (
            CodexHostRecordError,
            RecordChangedError,
            OSError,
            TypeError,
            ValueError,
        ) as error:
            gaps.append(
                projection_gap(
                    "codex",
                    analysis.session_id,
                    f"codex:turn:{turn.turn}",
                    f"{type(error).__name__}: {error}",
                    now,
                    input_keys=tuple(turn.inputs),
                )
            )
    return RecordScan(tuple(turns), tuple(gaps))


def scan_codex_record(
    home: Path, session_id: str, input_keys: Sequence[str], *, now: datetime, writer_alive: bool
) -> tuple[CodexRecordAnalysis | None, RecordScan]:
    try:
        analysis = analyze_codex_record(home, session_id, input_keys)
    except (CodexHostRecordError, OSError, TypeError, ValueError, zstandard.ZstdError) as error:
        gap = projection_gap(
            "codex",
            session_id,
            f"codex:record:{session_id}",
            f"{type(error).__name__}: {error}",
            now,
            input_keys=None,
        )
        return None, RecordScan((), (gap,))
    if analysis is None:
        return None, RecordScan()
    return analysis, scan_codex_context(analysis, now=now, writer_alive=writer_alive)
