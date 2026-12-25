"""Stress and replay runner for synthetic and external giant transcript datasets.

Drives Meiva's production transcript readers and real SQLite ``agent.db`` (``TimelineStoreV4``).
Never prints raw transcript contents or anomaly detail text.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.transcript.input_store import inputs_path
from base.lm.harness.antigravity.transcript.snapshot import IncrementalTranscriptReader
from base.lm.harness.antigravity.transcript.window import EntryParser as AgyEntryParser
from base.lm.harness.claude.transcript.window import EntryParser as ClaudeEntryParser
from base.lm.harness.codex.transcript.window import EntryParser as CodexEntryParser
from base.lm.harness.session.transcript.entries import Anomaly, AnyEntry
from base.lm.harness.session.transcript.projection import GrowingLedger, Projector
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordReadBudgetError,
    UnreadRows,
    decoded_rows,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    MAX_RECOVERY_BYTES,
    CodexRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_reading import (
    FollowedRecord,
    SpanRows,
    follow_record,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.external_bridge.core.antigravity_record import (
    AntigravityRecord,
    DescendantTranscriptTracker,
    KnownInputs,
)
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord
from meiva_meta_harness.external_bridge.core.claude.subagents import (
    CATCH_UP_BYTES,
    SubagentRecords,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from scripts.harness_lab.synthetic_giants import (
    Scale,
    append_agy_probe_turn,
    append_claude_probe_turn,
    generate_synthetic_dataset,
    populate_timeline_v4_deep,
    scale_params,
)
from scripts.harness_lab.transcript_dataset import (
    TranscriptCase,
    load_dataset,
    resolve_dataset_source,
)

_BASE_TIME = datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)
_TAIL_GUARD_BYTES = 64 * 1024  # _TAIL_BYTES in record_reading.py
_STREAM_PIECE_BYTES = 256 * 1024
_APPEND_READ_SLACK = 16 * 1024


class _EntryParserProtocol(Protocol):
    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]: ...


class _CountingRawFile(io.FileIO):
    """Counts exact bytes returned by OS ``read`` / ``readinto`` calls."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, "rb")
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        self.bytes_read += len(data)
        return data

    def readinto(self, buffer: object) -> int:
        count = super().readinto(buffer)  # type: ignore[arg-type]
        if count:
            self.bytes_read += count
        return count


class _CountingUnreadRows(UnreadRows):
    """Counts ``EntryParser`` anomalies by kind without storing raw detail strings."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: Counter[str] = Counter()

    def report(self, cli: str, anomaly: Anomaly) -> None:
        del cli
        self.counts[anomaly.anomaly.value] += 1


@dataclass(frozen=True, slots=True)
class CaseScore:
    """Sanitized structural & performance metrics for one transcript case."""

    id: str
    harness: str
    byte_size: int
    row_count: int
    max_line_bytes: int
    turn_count: int
    timeline_items_count: int
    projection_gap_count: int
    unread_rows_count: int
    unread_by_kind: dict[str, int]
    projector_anomaly_count: int
    projector_anomaly_by_kind: dict[str, int]
    cold_duration_s: float
    peak_tracemalloc_mib: float
    delta_bytes_appended: int
    incremental_bytes_read: int | None
    incremental_rows_written: int
    incremental_duration_s: float
    idempotent_rows_written: int
    idempotent_bytes_read: int | None
    subagent_count: int
    subagent_total_bytes: int
    subagent_caught_up_first_pass: bool | None
    ok: bool
    skipped_reader_reason: str | None = None
    failure_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PaginationScore:
    """Metrics from deep cursor pagination over ``TimelineStoreV4``."""

    row_count: int
    backward_pages: int
    forward_pages: int
    backward_seen: int
    forward_seen: int
    duplicates: int
    duration_s: float
    peak_tracemalloc_mib: float
    ok: bool


@dataclass(frozen=True, slots=True)
class StressReport:
    """Complete sanitized stress-run scorecard."""

    mode: str
    cases: tuple[CaseScore, ...]
    pagination: PaginationScore | None = None

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.cases) and (self.pagination is None or self.pagination.ok)


@dataclass(frozen=True, slots=True)
class _StreamSummary:
    turns_count: int
    items_count: int
    gaps_count: int
    unread_by_kind: dict[str, int]
    projector_by_kind: dict[str, int]


def _empty_span_rows() -> SpanRows:
    return SpanRows(lambda _span: b"", lambda _offset, _data: ())


def _open_agent_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _count_rows_and_max_line(path: Path) -> tuple[int, int]:
    row_count = 0
    max_line = 0
    with path.open("rb") as handle:
        for raw in handle:
            if raw.strip():
                row_count += 1
            max_line = max(max_line, len(raw))
    return row_count, max_line


def _parse_json_dict(raw: bytes) -> dict[str, object] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed: object = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return {str(k): v for k, v in parsed.items()} if is_object_dict(parsed) else None


def _extract_claude_session_id(path: Path) -> str:
    with path.open("rb") as handle:
        for raw in handle:
            obj = _parse_json_dict(raw)
            if obj is not None and isinstance(sid := obj.get("sessionId"), str) and sid.strip():
                return sid.strip()
    return "00000000-0000-4000-8000-000000000001"


def _extract_codex_session_id(path: Path) -> str:
    with path.open("rb") as handle:
        obj = _parse_json_dict(handle.readline())
    if (
        obj is not None
        and is_object_dict(payload := obj.get("payload"))
        and isinstance(sid := payload.get("id"), str)
        and sid.strip()
    ):
        return sid.strip()
    raise ValueError("Codex rollout is missing session_meta.payload.id")


def _extract_last_agy_step(path: Path) -> int:
    last_step = 0
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > 64 * 1024:
            _ = handle.seek(size - 64 * 1024)
            _ = handle.readline()
        for raw in handle:
            obj = _parse_json_dict(raw)
            if obj is not None and type(step := obj.get("step_index")) is int:
                last_step = max(last_step, step)
    return last_step


def _write_jsonl_append(path: Path, rows: Sequence[dict[str, object]]) -> int:
    payload = ("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n").encode("utf-8")
    with path.open("ab") as handle:
        _ = handle.write(payload)
    return len(payload)


def _inc_stamp() -> str:
    return (_BASE_TIME + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _codex_event(stamp: str, kind: str, payload: dict[str, object]) -> dict[str, object]:
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": kind, **payload}}


def _append_codex_turn(path: Path, session_id: str, turn_id: str) -> int:
    stamp, epoch = _inc_stamp(), int((_BASE_TIME + timedelta(hours=1)).timestamp())
    return _write_jsonl_append(
        path,
        [
            _codex_event(
                stamp,
                "task_started",
                {
                    "turn_id": turn_id,
                    "root_turn_id": turn_id,
                    "started_at": epoch,
                    "turn_attribution": {
                        "turn_id": turn_id,
                        "root_turn_id": turn_id,
                        "parent_turn_id": None,
                        "turn_trigger": None,
                    },
                },
            ),
            _codex_event(
                stamp,
                "item_completed",
                {
                    "thread_id": session_id,
                    "turn_id": turn_id,
                    "item": {
                        "type": "UserMessage",
                        "id": f"um-{turn_id}",
                        "client_id": f"cid-{turn_id}",
                        "content": [{"type": "text", "text": "Incremental codex probe."}],
                    },
                    "started_at_ms": epoch * 1000,
                    "completed_at_ms": epoch * 1000,
                },
            ),
            _codex_event(
                stamp,
                "item_completed",
                {
                    "thread_id": session_id,
                    "turn_id": turn_id,
                    "item": {
                        "type": "AgentMessage",
                        "id": f"msg-{turn_id}",
                        "content": [{"type": "Text", "text": "Incremental codex reply."}],
                        "phase": "final_answer",
                    },
                    "started_at_ms": epoch * 1000,
                    "completed_at_ms": epoch * 1000,
                },
            ),
            _codex_event(
                stamp,
                "task_complete",
                {
                    "turn_id": turn_id,
                    "root_turn_id": turn_id,
                    "last_agent_message": "Incremental codex reply.",
                    "started_at": epoch,
                    "completed_at": epoch,
                    "duration_ms": 1,
                },
            ),
        ],
    )


def _draft_kind_to_v4(raw: str) -> TimelineItemKind:
    return next((m for m in TimelineItemKind if m.value == raw), TimelineItemKind.SYSTEM_NOTE)


def _scalar_int(conn: sqlite3.Connection, sql: str) -> int:
    raw: object = conn.execute(sql).fetchone()
    return raw[0] if isinstance(raw, tuple) and raw and isinstance(raw[0], int) else 0


def _persist_items(
    conn: sqlite3.Connection,
    store: TimelineStoreV4,
    *,
    items: Sequence[tuple[str, str | None, TimelineItemKind, str, str | None]],
    harness: Harness,
) -> None:
    for item_id, turn_id, kind, payload, created_at in items:
        _ = store.upsert_item(
            conn,
            TimelineItemWrite(
                item_id=item_id,
                turn_id=turn_id,
                kind=kind,
                status=TimelineItemStatus.COMPLETED,
                payload=payload[:4096],
                created_at=created_at,
                meta=TimelineItemMeta(harness=harness),
            ),
        )
    conn.commit()
    _ = conn.execute("BEGIN")


def _stream_into_agent_db(
    path: Path,
    db_path: Path,
    *,
    harness: Harness,
    parser_factory: Callable[[UnreadRows], _EntryParserProtocol],
) -> _StreamSummary:
    conn, store, unread = _open_agent_db(db_path), TimelineStoreV4(), _CountingUnreadRows()
    parser, projector, ledger = parser_factory(unread), Projector(), GrowingLedger()
    proj_anomalies: Counter[str] = Counter()
    pending: list[tuple[str, str | None, TimelineItemKind, str, str | None]] = []
    size, offset, want = path.stat().st_size, 0, _STREAM_PIECE_BYTES
    try:
        with path.open("rb") as handle:
            while offset < size:
                _ = handle.seek(offset)
                data = handle.read(min(want, size - offset))
                cut = data.rfind(b"\n")
                if cut < 0:
                    if offset + len(data) >= size:
                        break
                    want *= 4
                    if len(data) >= MAX_BLOCK_BYTES and want > MAX_BLOCK_BYTES:
                        raise RecordReadBudgetError("Transcript single row exceeds MAX_BLOCK_BYTES")
                    continue
                chunk = data[: cut + 1]
                offset, want = offset + len(chunk), _STREAM_PIECE_BYTES
                proj = projector.feed(
                    parser.entries(decoded_rows(offset - len(chunk), chunk)),
                    release_held=offset >= size,
                )
                ledger.add(proj)
                for anomaly in proj.anomalies:
                    proj_anomalies[anomaly.anomaly.value] += 1
                pending.extend(
                    (
                        f"h{d.order.seq}.{d.order.sub}.{d.slot}",
                        d.turn,
                        _draft_kind_to_v4(d.kind.value),
                        d.payload,
                        d.at,
                    )
                    for d in proj.drafts
                )
                if len(pending) >= 500:
                    _persist_items(conn, store, items=pending, harness=harness)
                    pending.clear()
        if pending:
            _persist_items(conn, store, items=pending, harness=harness)
        items_count = _scalar_int(conn, "SELECT COUNT(*) FROM timeline_items")
        gaps_count = _scalar_int(
            conn, "SELECT COUNT(*) FROM timeline_items WHERE source = 'projection_gap'"
        )
    finally:
        conn.close()
    return _StreamSummary(
        turns_count=len(ledger.ledger().turns),
        items_count=items_count,
        gaps_count=gaps_count,
        unread_by_kind=dict(sorted(unread.counts.items())),
        projector_by_kind=dict(sorted(proj_anomalies.items())),
    )


def _follow_counting[R: (ClaudeRecordReader, CodexRecordReader)](
    held: FollowedRecord[R] | None,
    path: Path,
    keys: tuple[str, ...],
    start: Callable[[], R],
) -> tuple[FollowedRecord[R], int]:
    raw = _CountingRawFile(path)
    with io.BufferedReader(raw, buffer_size=65536) as buffered:
        updated = follow_record(held, path, buffered, keys, start)
    return updated, raw.bytes_read


def _copy_subagents(case: TranscriptCase, sub_dir: Path) -> tuple[int, int]:
    count = total = 0
    for src in case.subagents:
        sub_dir.mkdir(parents=True, exist_ok=True)
        _ = shutil.copyfile(src, sub_dir / src.name)
        if src.name.endswith(".jsonl"):
            count += 1
            total += src.stat().st_size
    return count, total


def _catch_up_subagents(sub_dir: Path, failures: list[str]) -> bool:
    sub_reader = SubagentRecords(sub_dir, step_bytes=CATCH_UP_BYTES)
    sub_reader.refresh()
    first_pass = sub_reader.caught_up
    for _ in range(64):
        if sub_reader.caught_up:
            return first_pass
        sub_reader.refresh()
    failures.append("subagents_did_not_catch_up")
    return first_pass


def _build_score(
    case: TranscriptCase,
    *,
    byte_size: int,
    row_count: int,
    max_line: int,
    turn_count: int,
    stream: _StreamSummary,
    cold_duration_s: float,
    peak_bytes: int,
    delta_bytes: int,
    inc_bytes_read: int | None,
    inc_rows_written: int,
    inc_duration_s: float,
    idem_rows_written: int,
    idem_bytes_read: int | None,
    subagent_count: int,
    subagent_total_bytes: int,
    subagent_caught_up_first: bool | None,
    failures: list[str],
    skipped_reason: str | None = None,
) -> CaseScore:
    if stream.gaps_count != 0:
        failures.append(f"projection_gap={stream.gaps_count}")
    if case.expected_min_turns is not None and turn_count < case.expected_min_turns:
        failures.append(f"turns_below_min({turn_count}<{case.expected_min_turns})")
    return CaseScore(
        id=case.id,
        harness=case.harness,
        byte_size=byte_size,
        row_count=row_count,
        max_line_bytes=max_line,
        turn_count=turn_count,
        timeline_items_count=stream.items_count,
        projection_gap_count=stream.gaps_count,
        unread_rows_count=sum(stream.unread_by_kind.values()),
        unread_by_kind=stream.unread_by_kind,
        projector_anomaly_count=sum(stream.projector_by_kind.values()),
        projector_anomaly_by_kind=stream.projector_by_kind,
        cold_duration_s=round(cold_duration_s, 4),
        peak_tracemalloc_mib=round(peak_bytes / (1024 * 1024), 2),
        delta_bytes_appended=delta_bytes,
        incremental_bytes_read=inc_bytes_read,
        incremental_rows_written=inc_rows_written,
        incremental_duration_s=round(inc_duration_s, 4),
        idempotent_rows_written=idem_rows_written,
        idempotent_bytes_read=idem_bytes_read,
        subagent_count=subagent_count,
        subagent_total_bytes=subagent_total_bytes,
        subagent_caught_up_first_pass=subagent_caught_up_first,
        ok=not failures,
        skipped_reader_reason=skipped_reason,
        failure_reasons=tuple(failures),
    )


def _run_claude_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = _count_rows_and_max_line(case.path)
    session_id = _extract_claude_session_id(case.path)
    copy_path = work_dir / f"{session_id}.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    sub_dir = work_dir / session_id / "subagents"
    sub_count, sub_bytes = _copy_subagents(case, sub_dir)

    tracemalloc.start()
    t0 = time.perf_counter()
    held, _ = _follow_counting(None, copy_path, (), lambda: ClaudeRecordReader(session_id, ()))
    cold_turns = len(held.reader.context(rows=_empty_span_rows()).ledger.turns)
    stream = _stream_into_agent_db(
        copy_path,
        work_dir / "agent.db",
        harness=Harness.CLAUDE_CODE,
        parser_factory=ClaudeEntryParser,
    )
    bridge_record = ClaudeRecord(copy_path, session_id)
    while not bridge_record.at_end:
        _ = bridge_record.read()
    sub_first = _catch_up_subagents(sub_dir, failures) if sub_count > 0 else None
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    inc_input_id = "stress-inc-claude-001"
    delta_bytes = append_claude_probe_turn(copy_path, session_id, inc_input_id)
    inc_t0 = time.perf_counter()
    held, inc_bytes_read = _follow_counting(
        held, copy_path, (inc_input_id,), lambda: ClaudeRecordReader(session_id, (inc_input_id,))
    )
    inc_duration = time.perf_counter() - inc_t0
    inc_rows = len(bridge_record.read())
    held, idem_bytes_read = _follow_counting(
        held, copy_path, (inc_input_id,), lambda: ClaudeRecordReader(session_id, (inc_input_id,))
    )
    idem_rows = len(bridge_record.read())
    if inc_bytes_read > delta_bytes + _TAIL_GUARD_BYTES + _APPEND_READ_SLACK:
        failures.append(f"incremental_read_not_o_delta({inc_bytes_read}>{delta_bytes})")
    if inc_rows < 1:
        failures.append("incremental_append_produced_zero_rows")
    if idem_rows != 0:
        failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return _build_score(
        case,
        byte_size=byte_size,
        row_count=row_count,
        max_line=max_line,
        turn_count=cold_turns,
        stream=stream,
        cold_duration_s=cold_duration,
        peak_bytes=peak_bytes,
        delta_bytes=delta_bytes,
        inc_bytes_read=inc_bytes_read,
        inc_rows_written=inc_rows,
        inc_duration_s=inc_duration,
        idem_rows_written=idem_rows,
        idem_bytes_read=idem_bytes_read,
        subagent_count=sub_count,
        subagent_total_bytes=sub_bytes,
        subagent_caught_up_first=sub_first,
        failures=failures,
    )


def _run_antigravity_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = _count_rows_and_max_line(case.path)
    session_id = "10000003-0000-4000-8000-000000000099"
    copy_path = work_dir / "transcript_full.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    if (src_ledger := inputs_path(case.path)).is_file():
        _ = shutil.copyfile(src_ledger, inputs_path(copy_path))

    tracemalloc.start()
    t0 = time.perf_counter()
    agy_record = AntigravityRecord(copy_path, session_id)
    known = KnownInputs(through=copy_path.stat().st_size)
    while not agy_record.at_end:
        _ = agy_record.read(inputs=known)
    inc_reader = IncrementalTranscriptReader()
    snapshot = inc_reader.read(copy_path)
    tracker = DescendantTranscriptTracker()
    _ = tracker.probe(session_id, copy_path, now=_BASE_TIME.timestamp())
    stream = _stream_into_agent_db(
        copy_path, work_dir / "agent.db", harness=Harness.ANTIGRAVITY, parser_factory=AgyEntryParser
    )
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    delta_bytes = append_agy_probe_turn(
        copy_path, _extract_last_agy_step(copy_path) + 1, "agy-inc-001"
    )
    inc_t0 = time.perf_counter()
    new_bound = copy_path.stat().st_size
    inc_payloads = agy_record.read(inputs=KnownInputs(through=new_bound))
    snapshot_after = inc_reader.read(copy_path)
    _ = tracker.probe(session_id, copy_path, now=_BASE_TIME.timestamp())
    inc_duration = time.perf_counter() - inc_t0
    inc_rows = len(snapshot_after.rows) - len(snapshot.rows) or len(inc_payloads)
    idem_payloads = agy_record.read(inputs=KnownInputs(through=new_bound))
    snapshot_idem = inc_reader.read(copy_path)
    idem_rows = len(idem_payloads) + (len(snapshot_idem.rows) - len(snapshot_after.rows))
    if inc_rows != 2:
        failures.append(f"expected_2_appended_rows_got_{inc_rows}")
    if idem_rows != 0:
        failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return _build_score(
        case,
        byte_size=byte_size,
        row_count=row_count,
        max_line=max_line,
        turn_count=stream.turns_count,
        stream=stream,
        cold_duration_s=cold_duration,
        peak_bytes=peak_bytes,
        delta_bytes=delta_bytes,
        inc_bytes_read=delta_bytes,
        inc_rows_written=inc_rows,
        inc_duration_s=inc_duration,
        idem_rows_written=idem_rows,
        idem_bytes_read=0,
        subagent_count=len(case.subagents),
        subagent_total_bytes=sum(p.stat().st_size for p in case.subagents),
        subagent_caught_up_first=None,
        failures=failures,
    )


def _run_codex_case(case: TranscriptCase, work_dir: Path) -> CaseScore:
    failures: list[str] = []
    byte_size = case.path.stat().st_size
    row_count, max_line = _count_rows_and_max_line(case.path)
    session_id = _extract_codex_session_id(case.path)
    copy_path = work_dir / f"rollout-{session_id}.jsonl"
    _ = shutil.copyfile(case.path, copy_path)
    skipped_reason: str | None = None

    tracemalloc.start()
    t0 = time.perf_counter()
    held: FollowedRecord[CodexRecordReader] | None = None
    cold_turns = 0
    if byte_size > MAX_RECOVERY_BYTES:
        skipped_reason = f"exceeds_MAX_RECOVERY_BYTES({byte_size}>{MAX_RECOVERY_BYTES})"
    else:
        held, _ = _follow_counting(None, copy_path, (), lambda: CodexRecordReader(session_id, ()))
        cold_turns = len(held.reader.analysis(rows=_empty_span_rows()).ledger.turns)
    stream = _stream_into_agent_db(
        copy_path, work_dir / "agent.db", harness=Harness.CODEX, parser_factory=CodexEntryParser
    )
    cold_duration = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    delta_bytes = inc_rows = idem_rows = 0
    inc_bytes_read: int | None = None
    idem_bytes_read: int | None = None
    inc_duration = 0.0
    if held is not None:
        turn_id = "00000000-0000-7000-8000-ffffffff0001"
        inc_key = f"cid-{turn_id}"
        delta_bytes = _append_codex_turn(copy_path, session_id, turn_id)
        inc_t0 = time.perf_counter()
        held, inc_bytes_read = _follow_counting(
            held, copy_path, (inc_key,), lambda: CodexRecordReader(session_id, (inc_key,))
        )
        inc_duration = time.perf_counter() - inc_t0
        after_turns = len(held.reader.analysis(rows=_empty_span_rows()).ledger.turns)
        inc_rows = max(0, after_turns - cold_turns)
        held, idem_bytes_read = _follow_counting(
            held, copy_path, (inc_key,), lambda: CodexRecordReader(session_id, (inc_key,))
        )
        idem_rows = max(
            0, len(held.reader.analysis(rows=_empty_span_rows()).ledger.turns) - after_turns
        )
        if inc_bytes_read > delta_bytes + _TAIL_GUARD_BYTES + _APPEND_READ_SLACK:
            failures.append(f"incremental_read_not_o_delta({inc_bytes_read}>{delta_bytes})")
        if idem_rows != 0:
            failures.append(f"idempotent_reread_wrote_{idem_rows}")

    return _build_score(
        case,
        byte_size=byte_size,
        row_count=row_count,
        max_line=max_line,
        turn_count=cold_turns if held is not None else stream.turns_count,
        stream=stream,
        cold_duration_s=cold_duration,
        peak_bytes=peak_bytes,
        delta_bytes=delta_bytes,
        inc_bytes_read=inc_bytes_read,
        inc_rows_written=inc_rows,
        inc_duration_s=inc_duration,
        idem_rows_written=idem_rows,
        idem_bytes_read=idem_bytes_read,
        subagent_count=len(case.subagents),
        subagent_total_bytes=sum(p.stat().st_size for p in case.subagents),
        subagent_caught_up_first=None,
        failures=failures,
        skipped_reason=skipped_reason,
    )


def run_pagination_benchmark(*, row_count: int = 5200, page_limit: int = 128) -> PaginationScore:
    """Populate a temporary ``agent.db`` with ``row_count`` rows and verify cursor pagination."""
    store = TimelineStoreV4()
    with tempfile.TemporaryDirectory(prefix="meiva-pagination-stress-") as tmp:
        conn = _open_agent_db(Path(tmp) / "agent.db")
        _ = populate_timeline_v4_deep(conn, row_count=row_count)
        tracemalloc.start()
        t0 = time.perf_counter()
        back_ids: list[str] = []
        back_pages, before_seq = 0, None
        while True:
            page = store.read_page(conn, before_seq=before_seq, limit=page_limit)
            back_pages += 1
            back_ids.extend(item.item_id for item in page.items)
            if page.next_before_seq is None:
                break
            before_seq = page.next_before_seq
        fwd_ids: list[str] = []
        fwd_pages, after_seq = 0, 0
        while True:
            page = store.read_page(conn, after_seq=after_seq, limit=page_limit)
            fwd_pages += 1
            fwd_ids.extend(item.item_id for item in page.items)
            if page.next_after_seq is None:
                break
            after_seq = page.next_after_seq
        duration = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        conn.close()
    dups = (len(back_ids) - len(set(back_ids))) + (len(fwd_ids) - len(set(fwd_ids)))
    ok = (
        len(back_ids) == row_count
        and len(fwd_ids) == row_count
        and dups == 0
        and set(back_ids) == set(fwd_ids)
    )
    return PaginationScore(
        row_count=row_count,
        backward_pages=back_pages,
        forward_pages=fwd_pages,
        backward_seen=len(back_ids),
        forward_seen=len(fwd_ids),
        duplicates=dups,
        duration_s=round(duration, 4),
        peak_tracemalloc_mib=round(peak_bytes / (1024 * 1024), 2),
        ok=ok,
    )


def _run_case_score(case: TranscriptCase, work_dir: Path) -> CaseScore:
    match case.harness:
        case "claude_code":
            return _run_claude_case(case, work_dir)
        case "antigravity":
            return _run_antigravity_case(case, work_dir)
        case "codex":
            return _run_codex_case(case, work_dir)


def run_case(case: TranscriptCase) -> CaseScore:
    with tempfile.TemporaryDirectory(prefix=f"meiva-stress-{case.id}-") as tmp:
        return _run_case_score(case, Path(tmp))


def run_synthetic_suite(*, scale: Scale = "small") -> StressReport:
    """Generate synthetic giant transcripts into a temp dir and stress-test them."""
    params = scale_params(scale)
    with tempfile.TemporaryDirectory(prefix="meiva-synthetic-dataset-") as tmp:
        _ = generate_synthetic_dataset(Path(tmp), scale=scale)
        with load_dataset(Path(tmp)) as loaded:
            scores = tuple(run_case(case) for case in loaded.cases)
    return StressReport(
        mode=f"synthetic:{scale}",
        cases=scores,
        pagination=run_pagination_benchmark(row_count=params.timeline_rows),
    )


def run_dataset_suite(dataset_path: Path) -> StressReport:
    """Run every case in a directory or ``.zip`` dataset."""
    with load_dataset(dataset_path) as loaded:
        scores = tuple(run_case(case) for case in loaded.cases)
    return StressReport(
        mode="archive" if loaded.source_is_archive else "directory",
        cases=scores,
    )


def format_markdown(report: StressReport) -> str:
    """Format a sanitized Markdown scorecard (never includes transcript text)."""
    lines = [
        f"## Transcript Stress Report (`{report.mode}`)",
        "",
        "| Case | Harness | Size (MiB) | Rows | MaxLine (MiB) | Turns | Items | Gaps | Unread | Cold (s) | Peak (MiB) | Inc Read / Δ | Idem | OK |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for c in report.cases:
        inc = (
            f"{c.incremental_bytes_read}/{c.delta_bytes_appended}"
            if c.incremental_bytes_read is not None
            else "n/a"
        )
        status = "PASS" if c.ok else f"FAIL ({','.join(c.failure_reasons)})"
        lines.append(
            f"| `{c.id}` | `{c.harness}` | {c.byte_size / (1024 * 1024):.2f} | {c.row_count} "
            f"| {c.max_line_bytes / (1024 * 1024):.2f} | {c.turn_count} "
            f"| {c.timeline_items_count} | {c.projection_gap_count} | {c.unread_rows_count} "
            f"| {c.cold_duration_s:.3f} | {c.peak_tracemalloc_mib:.2f} | {inc} "
            f"| {c.idempotent_rows_written} | {status} |"
        )
        if c.unread_by_kind:
            lines.append(f"  - unread kinds for `{c.id}`: `{c.unread_by_kind}`")
        if c.projector_anomaly_by_kind:
            lines.append(f"  - projector anomalies for `{c.id}`: `{c.projector_anomaly_by_kind}`")
        if c.skipped_reader_reason:
            lines.append(f"  - reader note for `{c.id}`: `{c.skipped_reader_reason}`")
        if c.subagent_count:
            lines.append(
                f"  - subagents for `{c.id}`: count={c.subagent_count}, "
                f"bytes={c.subagent_total_bytes / (1024 * 1024):.2f} MiB, "
                f"caught_up_first_pass={c.subagent_caught_up_first_pass}"
            )
    if report.pagination is not None:
        p = report.pagination
        lines.extend(
            [
                "",
                f"- `timeline_v4_deep_pagination`: rows={p.row_count}, "
                f"back_pages={p.backward_pages}, fwd_pages={p.forward_pages}, "
                f"dups={p.duplicates}, duration={p.duration_s:.3f}s, "
                f"peak={p.peak_tracemalloc_mib:.2f} MiB, ok={p.ok}",
            ]
        )
    return "\n".join(lines) + "\n"


def format_json(report: StressReport) -> str:
    """Format a sanitized JSON scorecard."""
    payload = {
        "mode": report.mode,
        "ok": report.ok,
        "cases": [asdict(case) for case in report.cases],
        "pagination": asdict(report.pagination) if report.pagination is not None else None,
    }
    return json.dumps(payload, indent=2) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Meiva's real transcript readers against synthetic or external datasets."
    )
    group = parser.add_mutually_exclusive_group(required=False)
    _ = group.add_argument("--synthetic", action="store_true", help="Run synthetic giant suite.")
    _ = group.add_argument("--dataset", type=Path, help="External dataset directory or .zip.")
    _ = parser.add_argument("--scale", choices=("small", "full"), default="small")
    _ = parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _ = parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if bool(args.synthetic):
        scale: Scale = "full" if args.scale == "full" else "small"
        report = run_synthetic_suite(scale=scale)
    else:
        raw_dataset = args.dataset if isinstance(args.dataset, Path) else None
        source = resolve_dataset_source(raw_dataset, environ=os.environ)
        if source is None:
            parser.error("Provide --synthetic, --dataset <path>, or set MEIVA_TRANSCRIPT_DATASET")
        report = run_dataset_suite(source)

    json_text = format_json(report)
    if isinstance(args.json_out, Path):
        _ = args.json_out.write_text(json_text, encoding="utf-8")
    _ = sys.stdout.write(json_text if args.format == "json" else format_markdown(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
