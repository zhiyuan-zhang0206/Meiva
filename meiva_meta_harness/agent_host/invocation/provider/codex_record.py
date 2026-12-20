from __future__ import annotations

import os
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO, Literal

import zstandard

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import TurnOrigin
from base.lm.harness.codex.transcript.rollout import parse_rollout
from base.lm.harness.codex.transcript.window import compressed_file, session_file
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import (
    RecordRow,
    file_signature,
    jsonl_rows,
)
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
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
    Projector,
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

from .work_record import project_work_record

# meiva:link base/lm/harness/docs/host-turn.md

_BOUNDARY_BYTES = 64
_DISCARD_BYTES = 128 * 1024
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
        if file_signature(opened) != file_signature(os.fstat(fd)):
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


@dataclass(frozen=True, slots=True)
class CodexRecordAnalysis:
    session_id: str
    rows: tuple[RecordRow, ...]
    header_rows: tuple[RecordRow, ...]
    ledger: TurnLedger
    row_offsets: tuple[int, ...]
    turns_by_id: Mapping[str, LedgerTurn]
    input_rows: Mapping[str, tuple[RecordRow, ...]]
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


def _read_codex_rows(
    home: Path, session_id: str
) -> tuple[tuple[RecordRow, ...], tuple[RecordRow, ...]] | None:
    plain = plain_rollout_path(home, session_id)
    if plain is not None:
        with open_rollout(plain) as (stream, opened):
            if opened.st_size > MAX_RECOVERY_BYTES:
                raise CodexHostRecordError("Codex rollout exceeds its read budget")
            _ = stream.seek(0)
            data = stream.read(opened.st_size)
            if len(data) != opened.st_size:
                raise CodexHostRecordError("Codex rollout was truncated")
    else:
        archive = canonical_rollout_path(compressed_file(home, session_id))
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
    header = _session_header(data, session_id)
    return read_rollout_rows(data), read_rollout_rows(header)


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


def _index_input_rows(rows: Sequence[RecordRow]) -> dict[str, tuple[RecordRow, ...]]:
    indexed: dict[str, list[RecordRow]] = {}
    for row in rows:
        observed = _user_item_event(row)
        if observed is not None and isinstance(key := observed[1].get("client_id"), str):
            indexed.setdefault(key, []).append(row)
    return {key: tuple(binds) for key, binds in indexed.items()}


def _input_row(rows: Sequence[RecordRow], key: str, turn_id: str) -> RecordRow | None:
    found: RecordRow | None = None
    found_item: Mapping[str, object] | None = None
    for row in rows:
        observed = _user_item_event(row)
        if observed is None:
            continue
        event, item = observed
        if item.get("client_id") != key:
            continue
        if (
            event.get("turn_id") != turn_id
            or event.get("root_turn_id", turn_id) != turn_id
            or not isinstance(item.get("id"), str)
            or not item["id"]
            or (found_item is not None and item != found_item)
        ):
            raise CodexHostRecordError("Codex input completed under an unexpected turn or item")
        if found is None:
            found, found_item = row, item
    return found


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


def _turn_index(
    rows: Sequence[RecordRow],
) -> tuple[
    dict[str, RecordRow], dict[str, tuple[RecordRow, ...]], dict[str, tuple[object, object]]
]:
    starts: dict[str, RecordRow] = {}
    stops: dict[str, list[RecordRow]] = {}
    timestamps: dict[str, list[object]] = {}
    for row in rows:
        causal = _codex_causal(row)
        if causal is None:
            continue
        payload, kind, turn = causal
        if kind == "task_started" and _parent_start(payload, turn):
            _ = starts.setdefault(turn, row)
        if kind == "task_complete" and stopped_payload(row, turn) is not None:
            stops.setdefault(turn, []).append(row)
        _index_time(timestamps, turn, kind, row.fields)
    return (
        starts,
        {turn: tuple(items) for turn, items in stops.items()},
        {turn: (times[0], times[1]) for turn, times in timestamps.items()},
    )


def _native_origins(
    ledger: TurnLedger, entries: Sequence[AnyEntry], keys: Collection[str]
) -> TurnLedger:
    """A model span already active when its first host input arrives kept its own origin."""
    first_input: dict[str, int] = {}
    first_work: dict[str, int] = {}
    for entry in entries:
        if entry.turn is None:
            continue
        if isinstance(entry, HumanInput) and entry.wire_id in keys:
            _ = first_input.setdefault(entry.turn, entry.order.seq)
        elif isinstance(entry, (AgentText, Reasoning, ToolCall, TokenUsage)):
            _ = first_work.setdefault(entry.turn, entry.order.seq)
    turns = tuple(
        replace(turn, origin=TurnOrigin.HARNESS)
        if turn.turn in first_work
        and (turn.turn not in first_input or first_work[turn.turn] < first_input[turn.turn])
        else turn
        for turn in ledger.turns
    )
    return replace(ledger, turns=turns)


def analyze_codex_record(
    home: Path, session_id: str, input_keys: Sequence[str]
) -> CodexRecordAnalysis | None:
    loaded = _read_codex_rows(home, session_id)
    if loaded is None:
        return None
    rows, header_rows = loaded
    entries = parse_rollout(
        ({**row.fields, "ordinal": row.offset} for row in rows), record=MAIN_RECORD
    )
    projector = Projector()
    for key in input_keys:
        projector.register(SentInput(key=key, wire_id=key, text="", parts=(InboundPart(key, ""),)))
    ledger = _native_origins(
        TurnLedger().fold(projector.feed(entries, release_held=True)),
        entries,
        frozenset(input_keys),
    )
    failures = {
        entry.turn: entry.message
        for entry in entries
        if isinstance(entry, Failure) and isinstance(entry.turn, str) and entry.message
    }
    starts, stops, timestamps = _turn_index(rows)
    return CodexRecordAnalysis(
        session_id,
        rows,
        header_rows,
        ledger,
        tuple(row.offset for row in rows),
        {turn.turn: turn for turn in reversed(ledger.turns)},
        _index_input_rows(rows),
        starts,
        stops,
        timestamps,
        failures,
    )


def _validate_span_row(
    row: RecordRow, start: RecordRow, *, session_id: str, provider_turn_id: str
) -> None:
    payload = row.fields.get("payload")
    if is_object_dict(payload) and payload.get("thread_id", session_id) != session_id:
        raise CodexHostRecordError("Codex turn span contains a different thread")
    causal = _codex_causal(row)
    if causal is None:
        return
    event, kind, turn_id = causal
    if turn_id == provider_turn_id:
        if kind == "task_started" and row is not start:
            raise CodexHostRecordError("Codex rollout has more than one start for the same turn ID")
        return
    attribution = event.get("turn_attribution")
    if not is_object_dict(attribution) or attribution.get("parent_turn_id") != provider_turn_id:
        raise CodexHostRecordError("Codex turn span crosses a different parent turn")


def _codex_completed_turn(
    analysis: CodexRecordAnalysis, provider_turn_id: str
) -> tuple[LedgerTurn, tuple[RecordRow, ...], RecordRow]:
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
        or start.offset < analysis.header_rows[0].end
    ):
        raise CodexHostRecordError("Codex turn record span is outside its read budget")
    lo = bisect_left(analysis.row_offsets, start.offset)
    hi = bisect_right(analysis.row_offsets, stop.offset, lo=lo)
    rows = analysis.rows[lo:hi]
    if not rows:
        raise CodexHostRecordError("Codex record does not describe this completed input turn")
    for row in rows:
        _validate_span_row(
            row, start, session_id=analysis.session_id, provider_turn_id=provider_turn_id
        )
    _validate_input_items(analysis, turn, start, stop)
    if turn.origin is TurnOrigin.INPUT:
        _validate_owned_items(rows, turn.inputs)
    return turn, rows, stop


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
    analysis: CodexRecordAnalysis, turn: LedgerTurn, start: RecordRow, stop: RecordRow
) -> None:
    prior = start.offset
    for key in turn.inputs:
        binding = _input_row(analysis.input_rows.get(key, ()), key, turn.turn)
        if binding is None or not prior < binding.offset < stop.offset:
            raise CodexHostRecordError("Codex record input order does not match the turn")
        prior = binding.offset


def read_codex_turn_call_rows(
    analysis: CodexRecordAnalysis, provider_turn_id: str
) -> tuple[RecordRow, ...]:
    return _codex_completed_turn(analysis, provider_turn_id)[1]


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
    _, _, stop = _codex_completed_turn(analysis, provider_turn_id)
    return _codex_reply_text(stop, provider_turn_id)


def read_codex_turn_input_timestamp(
    analysis: CodexRecordAnalysis, provider_turn_id: str, input_key: str
) -> str | None:
    turn = analysis.turns_by_id.get(provider_turn_id)
    if turn is None or input_key not in turn.inputs:
        return None
    row = _input_row(analysis.input_rows.get(input_key, ()), input_key, provider_turn_id)
    raw = None if row is None else row.fields.get("timestamp")
    return raw if isinstance(raw, str) else None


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
    _, rows, stop = _codex_completed_turn(analysis, provider_turn_id)
    return public_text(_codex_reply_text(stop, provider_turn_id)), project_work_record(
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
        except (CodexHostRecordError, OSError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    "codex",
                    analysis.session_id,
                    f"codex:turn:{turn.turn}",
                    f"{type(error).__name__}: {error}",
                    now,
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
        )
        return None, RecordScan((), (gap,))
    if analysis is None:
        return None, RecordScan()
    return analysis, scan_codex_context(analysis, now=now, writer_alive=writer_alive)
