"""I/O, byte-counting, and SQLite streaming helpers for transcript stress replay."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.entries import Anomaly, AnyEntry
from base.lm.harness.session.transcript.projection import GrowingLedger, Projector
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    UnreadRows,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    CodexRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_reading import (
    FollowedRecord,
    SpanRows,
    follow_record,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.external_bridge.core.claude.subagents import (
    CATCH_UP_BYTES,
    SubagentRecords,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from scripts.harness_lab.stress.scorecard import StreamSummary

BASE_TIME = datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)


class EntryParserProtocol(Protocol):
    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]: ...


class CountingRawFile(io.FileIO):
    """Counts exact bytes returned by OS ``read`` / ``readinto`` calls."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, "rb")
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        self.bytes_read += len(data)
        return data

    def readinto(self, buffer: object) -> int:
        if isinstance(buffer, bytearray):
            count = super().readinto(buffer)
        elif isinstance(buffer, memoryview):
            count = super().readinto(buffer.cast("B"))
        else:
            raise TypeError(f"Expected writable buffer, got {type(buffer).__name__}")
        if count:
            self.bytes_read += count
        return count


class CountingUnreadRows(UnreadRows):
    """Counts ``EntryParser`` anomalies by kind without storing raw detail strings."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: Counter[str] = Counter()

    def report(self, cli: str, anomaly: Anomaly) -> None:
        del cli
        self.counts[anomaly.anomaly.value] += 1


def empty_span_rows() -> SpanRows:
    return SpanRows(lambda _span: b"", lambda _offset, _data: ())


def open_agent_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def count_rows_and_max_line(path: Path) -> tuple[int, int]:
    row_count = 0
    max_line = 0
    with path.open("rb") as handle:
        for raw in handle:
            if raw.strip():
                row_count += 1
            max_line = max(max_line, len(raw))
    return row_count, max_line


def parse_json_dict(raw: bytes) -> dict[str, object] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = object_of(json.loads, stripped)
    except json.JSONDecodeError:
        return None
    return {str(k): v for k, v in parsed.items()} if is_object_dict(parsed) else None


def extract_claude_session_id(path: Path) -> str:
    with path.open("rb") as handle:
        for raw in handle:
            obj = parse_json_dict(raw)
            if obj is not None and isinstance(sid := obj.get("sessionId"), str) and sid.strip():
                return sid.strip()
    return "00000000-0000-4000-8000-000000000001"


def extract_codex_session_id(path: Path) -> str:
    with path.open("rb") as handle:
        obj = parse_json_dict(handle.readline())
    if (
        obj is not None
        and is_object_dict(payload := obj.get("payload"))
        and isinstance(sid := payload.get("id"), str)
        and sid.strip()
    ):
        return sid.strip()
    raise ValueError("Codex rollout is missing session_meta.payload.id")


def extract_last_agy_step(path: Path) -> int:
    last_step = 0
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > 64 * 1024:
            _ = handle.seek(size - 64 * 1024)
            _ = handle.readline()
        for raw in handle:
            obj = parse_json_dict(raw)
            if obj is not None and type(step := obj.get("step_index")) is int:
                last_step = max(last_step, step)
    return last_step


def write_jsonl_append(path: Path, rows: Sequence[dict[str, object]]) -> int:
    payload = ("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n").encode("utf-8")
    with path.open("ab") as handle:
        _ = handle.write(payload)
    return len(payload)


def _inc_stamp() -> str:
    return (BASE_TIME + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _codex_event(stamp: str, kind: str, payload: dict[str, object]) -> dict[str, object]:
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": kind, **payload}}


def append_codex_turn(path: Path, session_id: str, turn_id: str) -> int:
    stamp, epoch = _inc_stamp(), int((BASE_TIME + timedelta(hours=1)).timestamp())
    return write_jsonl_append(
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


def draft_kind_to_v4(raw: str) -> TimelineItemKind:
    return next((m for m in TimelineItemKind if m.value == raw), TimelineItemKind.SYSTEM_NOTE)


def scalar_int(conn: sqlite3.Connection, sql: str) -> int:
    raw = object_of(conn.execute(sql).fetchone)
    return raw[0] if isinstance(raw, tuple) and raw and isinstance(raw[0], int) else 0


def persist_items(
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


def stream_into_agent_db(
    path: Path,
    db_path: Path,
    *,
    harness: Harness,
    parser_factory: Callable[[UnreadRows], EntryParserProtocol],
) -> StreamSummary:
    conn, store, unread = open_agent_db(db_path), TimelineStoreV4(), CountingUnreadRows()
    parser, projector, ledger = parser_factory(unread), Projector(), GrowingLedger()
    proj_anomalies: Counter[str] = Counter()
    pending: list[tuple[str, str | None, TimelineItemKind, str, str | None]] = []

    def record_projection(entries: tuple[AnyEntry, ...], *, release_held: bool) -> None:
        proj = projector.feed(entries, release_held=release_held)
        ledger.add(proj)
        for anomaly in proj.anomalies:
            proj_anomalies[anomaly.anomaly.value] += 1
        pending.extend(
            (
                f"h{d.order.seq}.{d.order.sub}.{d.slot}",
                d.turn,
                draft_kind_to_v4(d.kind.value),
                d.payload,
                d.at,
            )
            for d in proj.drafts
        )
        if len(pending) >= 500:
            persist_items(conn, store, items=pending, harness=harness)
            pending.clear()

    def on_row(row: FileRow) -> None:
        record_projection(parser.entries((row,)), release_held=False)

    try:
        size = path.stat().st_size
        result = RecordFile(path).stream_rows_after(
            0, on_row=on_row, end_limit=size, max_row_bytes=MAX_BLOCK_BYTES
        )
        if result.end >= size:
            record_projection((), release_held=True)
        if pending:
            persist_items(conn, store, items=pending, harness=harness)
        items_count = scalar_int(conn, "SELECT COUNT(*) FROM timeline_items")
        gaps_count = scalar_int(
            conn, "SELECT COUNT(*) FROM timeline_items WHERE source = 'projection_gap'"
        )
    finally:
        conn.close()
    return StreamSummary(
        turns_count=len(ledger.ledger().turns),
        items_count=items_count,
        gaps_count=gaps_count,
        unread_by_kind=dict(sorted(unread.counts.items())),
        projector_by_kind=dict(sorted(proj_anomalies.items())),
    )


def follow_counting[R: (ClaudeRecordReader, CodexRecordReader)](
    held: FollowedRecord[R] | None,
    path: Path,
    keys: tuple[str, ...],
    start: Callable[[], R],
) -> tuple[FollowedRecord[R], int]:
    raw = CountingRawFile(path)
    with io.BufferedReader(raw, buffer_size=65536) as buffered:
        updated = follow_record(held, path, buffered, keys, start)
    return updated, raw.bytes_read


def copy_subagents(subagents: Sequence[Path], sub_dir: Path) -> tuple[int, int]:
    count = total = 0
    for src in subagents:
        sub_dir.mkdir(parents=True, exist_ok=True)
        _ = shutil.copyfile(src, sub_dir / src.name)
        if src.name.endswith(".jsonl"):
            count += 1
            total += src.stat().st_size
    return count, total


def catch_up_subagents(sub_dir: Path, failures: list[str]) -> bool:
    sub_reader = SubagentRecords(sub_dir, step_bytes=CATCH_UP_BYTES)
    sub_reader.refresh()
    first_pass = sub_reader.caught_up
    for _ in range(64):
        if sub_reader.caught_up:
            return first_pass
        sub_reader.refresh()
    failures.append("subagents_did_not_catch_up")
    return first_pass
