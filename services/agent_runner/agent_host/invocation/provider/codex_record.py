from __future__ import annotations

import os
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from io import BufferedReader, BytesIO
from operator import not_
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO, Literal, Self

import zstandard
from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.timeline_item import TimelineItem
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import TurnOrigin
from base.lm.harness.codex.transcript.output_evidence import (
    codex_input_timestamp,
    codex_record_input_keys,
    inspect_codex_rows,
    rollout_event_is_causal,
    rollout_parent_start,
)
from base.lm.harness.codex.transcript.rollout import parse_rollout
from base.lm.harness.codex.transcript.window import (
    compressed_file,
    session_file,
    unique_resume_rollout,
)
from base.lm.harness.session.evidence.model import (
    AbsentInSealedSegment,
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow, file_signature, jsonl_rows
from base.lm.harness.session.transcript.drafts import InboundPart, SentInput
from base.lm.harness.session.transcript.entries import MAIN_RECORD, Failure
from base.lm.harness.session.transcript.projection import (
    LedgerTurn,
    Projector,
    TurnLedger,
)
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, normalized_stamp
from services.agent_runner.agent_host.invocation.host_turn_types import (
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


class CodexHostRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1] = 1
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    input_key: str = Field(min_length=1, max_length=256)
    input_keys: tuple[str, ...] = Field(default=(), exclude_if=not_)
    start: int = Field(default=0, ge=0)
    end: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    header_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if not 0 < self.end - self.start <= MAX_BLOCK_BYTES:
            raise ValueError("Codex sealed turn exceeds its record span budget")
        if bool(self.start) != (self.header_digest is not None):
            raise ValueError("Codex append proof requires a companion session header")
        return self


@dataclass(frozen=True, slots=True)
class CodexRecordFloor:
    offset: int
    device: int
    inode: int
    header_digest: str
    boundary_digest: str


def canonical_rollout_path(path: Path | None) -> Path | None:
    if path is not None and path.resolve() != path:
        raise CodexHostRecordError("Codex rollout is not at its canonical provider path")
    return path


def plain_rollout_path(home: Path, session_id: str) -> Path | None:
    return canonical_rollout_path(session_file({"CODEX_HOME": str(home)}, session_id))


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


def _boundary(stream: BinaryIO, offset: int) -> str:
    width = min(offset, _BOUNDARY_BYTES)
    _ = stream.seek(offset - width)
    data = stream.read(width)
    if len(data) != width or not data.endswith(b"\n"):
        raise CodexHostRecordError("Codex rollout floor ends inside a row")
    return sha256(data).hexdigest()


def capture_codex_record_floor(
    home: Path, session_id: str, *, opened_rollout_path: str | None = None
) -> CodexRecordFloor:
    if opened_rollout_path is None:
        path = plain_rollout_path(home, session_id)
        if path is None:
            raise CodexHostRecordError("Codex app-server did not restore the plain rollout")
    else:
        try:
            path = unique_resume_rollout(home, session_id, allow_compressed=False)
        except (OSError, ValueError) as error:
            raise CodexHostRecordError("Codex app-server did not open a unique rollout") from error
        if Path(opened_rollout_path) != path:
            raise CodexHostRecordError("Codex app-server opened a different rollout")
    with open_rollout(path) as (stream, info):
        header = read_session_header(stream, session_id)
        return CodexRecordFloor(
            info.st_size,
            info.st_dev,
            info.st_ino,
            sha256(header).hexdigest(),
            _boundary(stream, info.st_size),
        )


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


def verify_codex_turn(
    rows: Sequence[RecordRow],
    session_id: str,
    turn_id: str,
    input_key: str,
    input_keys: tuple[str, ...] = (),
) -> None:
    attempt = InputAttempt(RecordBinding(session_id, session_id, 1), input_key, input_key)
    if input_keys and (input_keys[0] != input_key or len(set(input_keys)) != len(input_keys)):
        raise CodexHostRecordError("Codex steering receipt sequence is invalid")
    reconciled = inspect_codex_rows(
        rows, attempt, allow_empty_completion=True, steered=input_keys[1:]
    )
    if (
        not isinstance(reconciled.output, (ConfirmedOutput, AbsentInSealedSegment))
        or reconciled.output.segment.segment_id != turn_id
    ):
        raise CodexHostRecordError(
            "Codex rollout cannot prove the submitted input and stopped turn"
        )


def _match_floor(
    stream: BinaryIO, opened: os.stat_result, session_id: str, floor: CodexRecordFloor
) -> bytes:
    if (opened.st_dev, opened.st_ino) != (
        floor.device,
        floor.inode,
    ) or opened.st_size < floor.offset:
        raise CodexHostRecordError("Codex rollout was replaced after dispatch")
    header = read_session_header(stream, session_id)
    if (
        sha256(header).hexdigest() != floor.header_digest
        or _boundary(stream, floor.offset) != floor.boundary_digest
    ):
        raise CodexHostRecordError("Codex rollout boundary changed after dispatch")
    return header


def _read_append(
    path: Path, session_id: str, floor: CodexRecordFloor | None
) -> tuple[bytes, bytes]:
    with open_rollout(path) as (stream, opened):
        header = _match_floor(stream, opened, session_id, floor) if floor is not None else b""
        start = floor.offset if floor is not None else 0
        extent = opened.st_size - start
        if not 0 < extent <= MAX_BLOCK_BYTES:
            raise CodexHostRecordError("Codex rollout append is empty or exceeds its read budget")
        _ = stream.seek(start)
        data = stream.read(extent)
        if len(data) != extent:
            raise CodexHostRecordError("Codex rollout append was truncated")
        return header, data


def prove_codex_host_turn(
    home: Path,
    session_id: str,
    turn_id: str,
    input_key: str,
    *,
    floor: CodexRecordFloor | None = None,
    input_keys: tuple[str, ...] = (),
) -> CodexHostRecord:
    path = plain_rollout_path(home, session_id)
    if path is None:
        raise CodexHostRecordError("Codex rollout is missing after turn completion")
    header, data = _read_append(path, session_id, floor)
    start = floor.offset if floor is not None else 0
    rows = read_rollout_rows(data, start=start)
    stops = [row.end for row in rows if stopped_payload(row, turn_id) is not None]
    if len(stops) != 1:
        raise CodexHostRecordError("Codex rollout has no unique stop for the submitted turn")
    stopped = tuple(row for row in rows if row.end <= stops[0])
    record_keys = codex_record_input_keys(stopped, turn_id, input_key, input_keys)
    if record_keys is None:
        raise CodexHostRecordError("Codex steering receipt sequence is invalid")
    sealed = stopped if len(record_keys) > 1 else rows
    verify_codex_turn(
        (*read_rollout_rows(header), *sealed) if header else sealed,
        session_id,
        turn_id,
        input_key,
        record_keys,
    )
    return CodexHostRecord(
        session_id=session_id,
        turn_id=turn_id,
        input_key=input_key,
        input_keys=record_keys if len(record_keys) > 1 else (),
        start=start,
        end=stops[0],
        digest=sha256(data[: stops[0] - start]).hexdigest(),
        header_digest=floor.header_digest if floor is not None else None,
    )


def recover_codex_host_turn(
    home: Path,
    session_id: str,
    turn_id: str,
    input_key: str,
    *,
    input_keys: tuple[str, ...] = (),
) -> CodexHostRecord:
    path = plain_rollout_path(home, session_id)
    if path is None:
        raise CodexHostRecordError("Codex rollout is missing from its provider home")
    with open_rollout(path) as (stream, opened):
        if opened.st_size > MAX_RECOVERY_BYTES:
            raise CodexHostRecordError("Codex rollout exceeds its recovery read budget")
        header = read_session_header(stream, session_id)
        start = _recovery_start(stream, opened.st_size, turn_id, input_key)
        floor = CodexRecordFloor(
            start,
            opened.st_dev,
            opened.st_ino,
            sha256(header).hexdigest(),
            _boundary(stream, start),
        )
        return prove_codex_host_turn(
            home, session_id, turn_id, input_key, floor=floor, input_keys=input_keys
        )


def find_codex_input_turn(home: Path, session_id: str, input_key: str) -> str | None:
    """The native turn whose submitted user message carries this input key, read from the rollout."""
    path = plain_rollout_path(home, session_id)
    if path is None:
        return None
    with open_rollout(path) as (stream, opened):
        if opened.st_size > MAX_RECOVERY_BYTES:
            raise CodexHostRecordError("Codex rollout exceeds its recovery read budget")
        _ = read_session_header(stream, session_id)
        while (offset := stream.tell()) < opened.st_size:
            payload = _read_recovery_event(stream, opened.st_size - offset)
            item = None if payload is None else payload.get("item")
            if (
                payload is not None
                and payload.get("type") == "item_completed"
                and is_object_dict(item)
                and item.get("type") == "UserMessage"
                and item.get("client_id") == input_key
                and isinstance(turn := payload.get("turn_id"), str)
            ):
                return turn
    return None


def _recovery_start(stream: BinaryIO, size: int, turn_id: str, input_key: str) -> int:
    start: int | None = None
    matched = False
    while (offset := stream.tell()) < size:
        payload = _read_recovery_event(stream, size - offset)
        if payload is None:
            continue
        native_turn = payload.get("turn_id")
        if start is None and native_turn == turn_id:
            if payload.get("type") != "task_started":
                raise CodexHostRecordError("Codex recovery turn has no leading start")
            start = offset
        item = payload.get("item")
        if (
            payload.get("type") == "item_completed"
            and is_object_dict(item)
            and item.get("type") == "UserMessage"
            and item.get("client_id") == input_key
        ):
            if native_turn != turn_id:
                raise CodexHostRecordError("Codex recovery requires a unique submitted input")
            matched = True
    if start is None or not matched:
        raise CodexHostRecordError("Codex recovery requires a unique submitted input")
    return start


def _read_recovery_event(stream: BinaryIO, remaining: int) -> Mapping[str, object] | None:
    line = stream.readline(min(MAX_BLOCK_BYTES + 1, remaining))
    if len(line) > MAX_BLOCK_BYTES:
        raise CodexHostRecordError("Codex rollout row exceeds its read budget")
    row = read_rollout_rows(line)[0].fields
    payload = row.get("payload")
    if (
        row.get("type") == "event_msg"
        and is_object_dict(payload)
        and rollout_event_is_causal(payload)
    ):
        return payload
    return None


def _skip_to(stream: BinaryIO, offset: int, *, current: int) -> None:
    if stream.seekable():
        _ = stream.seek(offset)
        return
    remaining = offset - current
    while remaining > 0:
        if not (part := stream.read(min(remaining, _DISCARD_BYTES))):
            raise CodexHostRecordError("Compressed Codex rollout ended before the sealed span")
        remaining -= len(part)


def _read_span(stream: BinaryIO, evidence: CodexHostRecord) -> tuple[bytes, bytes]:
    header = b""
    if evidence.header_digest is not None:
        header = read_session_header(stream, evidence.session_id)
        if len(header) > evidence.start or sha256(header).hexdigest() != evidence.header_digest:
            raise CodexHostRecordError("Codex rollout header changed")
        if len(header) < evidence.start:
            _skip_to(stream, evidence.start - 1, current=len(header))
            if stream.read(1) != b"\n":
                raise CodexHostRecordError("Codex sealed span starts inside a row")
    return header, stream.read(evidence.end - evidence.start)


def _sealed_basis(home: Path, evidence: CodexHostRecord) -> tuple[bytes, bytes]:
    if (path := plain_rollout_path(home, evidence.session_id)) is not None:
        with open_rollout(path) as (raw, _info):
            return _read_span(raw, evidence)
    archive = canonical_rollout_path(
        compressed_file({"CODEX_HOME": str(home)}, evidence.session_id)
    )
    if archive is None:
        raise CodexHostRecordError("Codex rollout is missing from its provider home")
    try:
        with (
            open_rollout(archive) as (raw, _info),
            zstandard.ZstdDecompressor().stream_reader(
                raw, read_across_frames=True, closefd=False
            ) as decompressed,
            BufferedReader(decompressed) as stream,
        ):
            return _read_span(stream, evidence)
    except zstandard.ZstdError as error:
        raise CodexHostRecordError("Compressed Codex rollout cannot be decoded") from error


def read_codex_host_reply(home: Path, evidence: CodexHostRecord) -> str:
    return _sealed_reply(home, evidence)[0]


def read_codex_sealed_rows(home: Path, evidence: CodexHostRecord) -> tuple[RecordRow, ...]:
    return _sealed_reply(home, evidence)[1]


def read_codex_input_timestamp(home: Path, evidence: CodexHostRecord, key: str) -> str | None:
    if key not in (evidence.input_keys or (evidence.input_key,)):
        return None
    _, rows = _sealed_reply(home, evidence)
    return codex_input_timestamp(rows, key, evidence.turn_id)


def read_codex_reply_with_work(
    home: Path,
    evidence: CodexHostRecord,
    input_key: str,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    raw, rows = _sealed_reply(home, evidence)
    if input_key != evidence.input_key:
        return None
    return public_text(raw), project_work_record(
        "codex", input_key, rows, input_keys=evidence.input_keys
    )


def _sealed_reply(home: Path, evidence: CodexHostRecord) -> tuple[str, tuple[RecordRow, ...]]:
    header, data = _sealed_basis(home, evidence)
    if len(data) != evidence.end - evidence.start or sha256(data).hexdigest() != evidence.digest:
        raise CodexHostRecordError("Codex reply record no longer matches its sealed span")
    rows = read_rollout_rows(data, start=evidence.start)
    verify_codex_turn(
        (*read_rollout_rows(header), *rows) if header else rows,
        evidence.session_id,
        evidence.turn_id,
        evidence.input_key,
        evidence.input_keys,
    )
    stop = stopped_payload(rows[-1], evidence.turn_id)
    if stop is None:
        raise CodexHostRecordError("Codex rollout has an unexpected closing row")
    reply = stop.get("last_agent_message")
    if reply is None:
        return "", rows
    if not isinstance(reply, str):
        raise CodexHostRecordError("Codex closing row has an invalid reply body")
    return reply, rows


@dataclass(frozen=True, slots=True)
class CodexRecordAnalysis:
    session_id: str
    rows: tuple[RecordRow, ...]
    header_rows: tuple[RecordRow, ...]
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
    header = _session_header(data, session_id)
    return read_rollout_rows(data), read_rollout_rows(header)


def codex_record_signature(home: Path, session_id: str) -> tuple[int, ...] | None:
    try:
        path = plain_rollout_path(home, session_id) or canonical_rollout_path(
            compressed_file({"CODEX_HOME": str(home)}, session_id)
        )
        if path is None:
            return None
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _codex_causal(row: RecordRow) -> tuple[Mapping[str, object], str, str] | None:
    fields = row.fields
    payload = fields.get("payload")
    if (
        fields.get("type") != "event_msg"
        or not is_object_dict(payload)
        or not rollout_event_is_causal(payload)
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
        if kind == "task_started" and rollout_parent_start(payload, turn):
            _ = starts.setdefault(turn, row)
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
    ledger = TurnLedger().fold(projector.feed(entries, release_held=True))
    failures = {
        entry.turn: entry.message
        for entry in entries
        if isinstance(entry, Failure) and isinstance(entry.turn, str) and entry.message
    }
    starts, stops, timestamps = _turn_index(rows)
    return CodexRecordAnalysis(
        session_id, rows, header_rows, ledger, starts, stops, timestamps, failures
    )


def _codex_completed_turn(
    analysis: CodexRecordAnalysis, provider_turn_id: str
) -> tuple[LedgerTurn, tuple[RecordRow, ...], RecordRow]:
    turn = next((turn for turn in analysis.ledger.turns if turn.turn == provider_turn_id), None)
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
    rows = tuple(row for row in analysis.rows if start.offset <= row.offset <= stop.offset)
    if not rows:
        raise CodexHostRecordError("Codex record does not describe this completed input turn")
    if turn.inputs:
        recorded = codex_record_input_keys(rows, turn.turn, turn.inputs[0], tuple(turn.inputs))
        if recorded is None:
            raise CodexHostRecordError("Codex record input keys do not match the turn")
        verify_codex_turn(
            (*analysis.header_rows, *rows), analysis.session_id, turn.turn, recorded[0], recorded
        )
    return turn, rows, stop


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
    turn = next((turn for turn in analysis.ledger.turns if turn.turn == provider_turn_id), None)
    if turn is None or input_key not in turn.inputs:
        return None
    return codex_input_timestamp(analysis.rows, turn.inputs[0], provider_turn_id)


def read_codex_turn_reply_with_work(
    analysis: CodexRecordAnalysis,
    provider_turn_id: str,
    input_key: str,
    *,
    public_text: Callable[[str], str | None],
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    turn = next((turn for turn in analysis.ledger.turns if turn.turn == provider_turn_id), None)
    if turn is None or not turn.inputs or input_key not in turn.inputs:
        return None
    _, rows, stop = _codex_completed_turn(analysis, provider_turn_id)
    return public_text(_codex_reply_text(stop, provider_turn_id)), project_work_record(
        "codex", turn.inputs[0], rows, input_keys=turn.inputs
    )


def _codex_observation(
    analysis: CodexRecordAnalysis,
    turn: LedgerTurn,
    origin: Literal["input", "cli"],
    status: ProjectedTurnStatus,
) -> TurnObservation:
    start_raw, end_raw = analysis.timestamps.get(turn.turn, (None, None))
    if status is ProjectedTurnStatus.COMPLETED:
        if turn.inputs:
            _ = _codex_completed_turn(analysis, turn.turn)
        elif len(analysis.stops.get(turn.turn, ())) != 1:
            raise CodexHostRecordError("Codex rollout has no unique stop for the submitted turn")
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
        origin = "cli" if turn.origin is TurnOrigin.HARNESS else "input"
        status = projected_turn_status(turn.status)
        if status is None or (origin == "input" and not turn.inputs):
            continue
        if origin == "cli" and not turn.inputs and turn.turn not in analysis.starts:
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
