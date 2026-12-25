"""CI gate for giant transcripts, boundary crossings, incremental tailing, and deep pagination.

Synthesizes all payloads dynamically in ``tmp_path`` (zero committed blobs and zero real user
data) and exercises ``ClaudeRecordReader``, ``IncrementalTranscriptReader``, ``EntryParser``,
``Projector``, and real SQLite ``agent.db`` (``TimelineStoreV4``).
"""

from __future__ import annotations

import io
import json
import sqlite3
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    inputs_path,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import IncrementalTranscriptReader
from base.lm.harness.antigravity.transcript.window import EntryParser as AgyEntryParser
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.parse import ParseState as ClaudeParseState
from base.lm.harness.claude.transcript.parse import parse_row as parse_claude_row
from base.lm.harness.session.transcript.entries import Anomaly, ToolCall, ToolResult, ToolStatus
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordReader,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_reading import (
    SpanRows,
    follow_record,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_BASE_TIME = datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
_CLAUDE_TAIL_GUARD = 64 * 1024
_APPEND_SLACK = 16 * 1024


class _CountingRawFile(io.FileIO):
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


def _stamp(sec: int) -> str:
    return (_BASE_TIME + timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _dump(row: dict[str, object]) -> bytes:
    return (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")


def _empty_span_rows() -> SpanRows:
    return SpanRows(lambda _span: b"", lambda _offset, _data: ())


def _claude_user(
    session_id: str, uuid: str, parent: str | None, prompt_id: str, content: object, sec: int
) -> dict[str, object]:
    return {
        "parentUuid": parent,
        "isSidechain": False,
        "promptId": prompt_id,
        "type": "user",
        "message": {"role": "user", "content": content},
        "uuid": uuid,
        "timestamp": _stamp(sec),
        "cwd": "/synthetic/ci",
        "sessionId": session_id,
        "version": "2.1.322",
    }


def _claude_assistant(
    session_id: str,
    uuid: str,
    parent: str,
    msg_id: str,
    content: list[dict[str, object]],
    stop_reason: str,
    sec: int,
) -> dict[str, object]:
    return {
        "parentUuid": parent,
        "isSidechain": False,
        "type": "assistant",
        "message": {
            "model": "claude-synthetic",
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        "uuid": uuid,
        "timestamp": _stamp(sec),
        "cwd": "/synthetic/ci",
        "sessionId": session_id,
        "version": "2.1.322",
    }


def test_claude_giant_single_line_incremental_tail_and_idempotency(tmp_path: Path) -> None:
    session_id = "c1000001-0000-4000-8000-000000000001"
    record_path = tmp_path / f"{session_id}.jsonl"
    giant_b64 = "QUJD" * ((8 * 1024 * 1024 + 256 * 1024) // 4)  # > 8 MiB single line

    u1, a1 = key_uuid("ci-g-1"), "c1000003-0000-4000-8000-000000000001"
    u2, a2 = key_uuid("ci-g-2"), "c1000003-0000-4000-8000-000000000002"
    r2, a3 = "c1000004-0000-4000-8000-000000000003", "c1000003-0000-4000-8000-000000000004"
    with record_path.open("wb") as handle:
        _ = handle.write(_dump(_claude_user(session_id, u1, None, "p1", "Before giant.", 1)))
        _ = handle.write(
            _dump(
                _claude_assistant(
                    session_id, a1, u1, "msg_1", [{"type": "text", "text": "Ok."}], "end_turn", 2
                )
            )
        )
        _ = handle.write(_dump(_claude_user(session_id, u2, a1, "p2", "Giant shot.", 3)))
        _ = handle.write(
            _dump(
                _claude_assistant(
                    session_id,
                    a2,
                    u2,
                    "msg_2",
                    [{"type": "tool_use", "id": "toolu_g1", "name": "Read", "input": {}}],
                    "tool_use",
                    4,
                )
            )
        )
        _ = handle.write(
            _dump(
                _claude_user(
                    session_id,
                    r2,
                    a2,
                    "p2",
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_g1",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": giant_b64,
                                    },
                                }
                            ],
                        }
                    ],
                    5,
                )
            )
        )
        _ = handle.write(
            _dump(
                _claude_assistant(
                    session_id, a3, r2, "msg_3", [{"type": "text", "text": "Done."}], "end_turn", 6
                )
            )
        )

    assert record_path.stat().st_size > 8 * 1024 * 1024
    tracemalloc.start()
    raw = _CountingRawFile(record_path)
    with io.BufferedReader(raw, buffer_size=65536) as buf:
        held = follow_record(
            None,
            record_path,
            buf,
            ("ci-g-1", "ci-g-2"),
            lambda: ClaudeRecordReader(session_id, ("ci-g-1", "ci-g-2")),
        )
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(held.reader.context(rows=_empty_span_rows()).ledger.turns) == 2
    assert peak_bytes < 128 * 1024 * 1024

    # Append one small turn and prove O(delta) incremental tailing (no full 8+ MiB re-read).
    u3, a4 = key_uuid("ci-g-3"), "c1000003-0000-4000-8000-000000000005"
    delta = _dump(_claude_user(session_id, u3, a3, "p3", "After giant.", 7)) + _dump(
        _claude_assistant(
            session_id, a4, u3, "msg_4", [{"type": "text", "text": "Tail ok."}], "end_turn", 8
        )
    )
    with record_path.open("ab") as handle:
        _ = handle.write(delta)

    inc_raw = _CountingRawFile(record_path)
    with io.BufferedReader(inc_raw, buffer_size=65536) as buf:
        held = follow_record(
            held,
            record_path,
            buf,
            ("ci-g-1", "ci-g-2", "ci-g-3"),
            lambda: ClaudeRecordReader(session_id, ("ci-g-1", "ci-g-2", "ci-g-3")),
        )
    assert inc_raw.bytes_read <= len(delta) + _CLAUDE_TAIL_GUARD + _APPEND_SLACK
    assert len(held.reader.context(rows=_empty_span_rows()).ledger.turns) == 3

    # Idempotent re-read reads only the bounded tail guard.
    idem_raw = _CountingRawFile(record_path)
    with io.BufferedReader(idem_raw, buffer_size=65536) as buf:
        held = follow_record(
            held,
            record_path,
            buf,
            ("ci-g-1", "ci-g-2", "ci-g-3"),
            lambda: ClaudeRecordReader(session_id, ("ci-g-1", "ci-g-2", "ci-g-3")),
        )
    assert idem_raw.bytes_read <= _CLAUDE_TAIL_GUARD
    assert len(held.reader.context(rows=_empty_span_rows()).ledger.turns) == 3


def test_claude_multi_compaction_and_bookkeeping_rows(tmp_path: Path) -> None:
    session_id = "c2000001-0000-4000-8000-000000000001"
    record_path = tmp_path / f"{session_id}.jsonl"
    keys: list[str] = []
    sec = 1
    parent: str | None = None
    with record_path.open("wb") as handle:
        for turn in range(1, 121):
            key = f"ci-long-{turn}"
            keys.append(key)
            u_uuid = key_uuid(key)
            a_uuid = f"c2000003-0000-4000-8000-{turn:012x}"
            _ = handle.write(
                _dump(_claude_user(session_id, u_uuid, parent, f"p{turn}", f"t{turn}", sec))
            )
            sec += 1
            _ = handle.write(
                _dump(
                    _claude_assistant(
                        session_id,
                        a_uuid,
                        u_uuid,
                        f"msg_{turn}",
                        [{"type": "text", "text": f"r{turn}"}],
                        "end_turn",
                        sec,
                    )
                )
            )
            parent = a_uuid
            sec += 1
            if turn == 60:
                for c_idx in range(1, 7):
                    c_uuid = f"c2000005-0000-4000-8000-{c_idx:012x}"
                    _ = handle.write(
                        _dump(
                            {
                                "parentUuid": None,
                                "logicalParentUuid": parent,
                                "isSidechain": False,
                                "type": "system",
                                "subtype": "compact_boundary",
                                "content": "Compacted",
                                "isMeta": False,
                                "timestamp": _stamp(sec),
                                "uuid": c_uuid,
                                "level": "info",
                                "sessionId": session_id,
                            }
                        )
                    )
                    parent = c_uuid
                    sec += 1

    with record_path.open("rb") as raw:
        held = follow_record(
            None,
            record_path,
            raw,
            tuple(keys),
            lambda: ClaudeRecordReader(session_id, tuple(keys)),
        )
    assert len(held.reader.context(rows=_empty_span_rows()).ledger.turns) == 120

    # Regression: newly observed real-session bookkeeping/context rows emit zero anomalies.
    c_state = ClaudeParseState()
    c_rows: tuple[dict[str, object], ...] = (
        {
            "type": "system",
            "subtype": "subagent_file_changes",
            "uuid": "c2000009-0000-4000-8000-000000000001",
            "timestamp": _stamp(500),
            "isSidechain": False,
            "bashEditDiff": "",
        },
        {
            "type": "attachment",
            "uuid": "c2000009-0000-4000-8000-000000000002",
            "timestamp": _stamp(501),
            "isSidechain": False,
            "attachment": {"type": "session_cron_carry", "tasks": []},
        },
        {
            "type": "attachment",
            "uuid": "c2000009-0000-4000-8000-000000000003",
            "timestamp": _stamp(502),
            "isSidechain": False,
            "attachment": {"type": "batching_reminder_sent", "text": "", "clearAt": 1},
        },
    )
    for row in c_rows:
        c_state, parsed = parse_claude_row(c_state, row, line=1)
        assert not [e for e in parsed if isinstance(e, Anomaly)]


def _assert_incremental_compaction(record_path: Path, half_line: bytes, cut: int) -> None:
    tracemalloc.start()
    reader = IncrementalTranscriptReader()
    initial_snap = reader.read(record_path)
    agy_cur, _agy_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(initial_snap.rows) == 5
    assert initial_snap.rows[2]["media"] == [{}]
    # The 4+ MiB inline media payload must not remain resident in the incremental reader cache.
    assert agy_cur < 1024 * 1024
    with record_path.open("ab") as handle:
        _ = handle.write(half_line[cut:])
    snap_full = reader.read(record_path)
    assert len(snap_full.rows) == 6
    assert any(row.get("step_index") == 4 for row in snap_full.rows)


def test_antigravity_max_scan_boundary_truncated_tail_and_parser_regressions(
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "transcript_full.jsonl"
    ledger = inputs_path(record_path)
    giant_media = "A" * (MAX_SCAN_BYTES + 256 * 1024)

    with record_path.open("wb") as handle:
        p0 = "Early prompt."
        record_sent_input(
            ledger,
            key="k-early",
            min_offset=handle.tell(),
            text_sha256=text_sha256(request_body(p0) or p0),
            image_count=0,
            media_count=0,
        )
        _ = handle.write(
            _dump(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "created_at": _stamp(1),
                    "content": f"<USER_REQUEST>\n{p0}\n</USER_REQUEST>",
                }
            )
        )
        _ = handle.write(
            _dump(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "created_at": _stamp(2),
                    "content": "Early reply.",
                    "truncated_fields": ["thinking"],
                }
            )
        )
        _ = handle.write(
            _dump(
                {
                    "step_index": 2,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "created_at": _stamp(3),
                    "content": "<USER_REQUEST>\nGiant media.\n</USER_REQUEST>",
                    "media": [{"mime_type": "image/png", "inline_data": giant_media}],
                }
            )
        )
        _ = handle.write(
            _dump(
                {
                    "step_index": 3,
                    "type": "CHECKPOINT",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "created_at": _stamp(4),
                    "content": "Compacted checkpoint.",
                }
            )
        )
        p_tail = "Late prompt past MAX_SCAN_BYTES."
        record_sent_input(
            ledger,
            key="k-late",
            min_offset=handle.tell(),
            text_sha256=text_sha256(request_body(p_tail) or p_tail),
            image_count=0,
            media_count=0,
        )
        _ = handle.write(
            _dump(
                {
                    "step_index": 4,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "created_at": _stamp(5),
                    "content": f"<USER_REQUEST>\n{p_tail}\n</USER_REQUEST>",
                }
            )
        )

    # Half-line stays unread until newline completes it.
    half_line = _dump(
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": _stamp(6),
            "content": "Split line reply.",
        }
    )
    cut = len(half_line) // 2
    with record_path.open("ab") as handle:
        _ = handle.write(half_line[:cut])

    _assert_incremental_compaction(record_path, half_line, cut)

    # Regressions from real giant Antigravity transcripts (exercised through EntryParser door):
    # 1) tool_call omitting 'args' defaults to {} (malformed non-dict 'args' still errors).
    from loguru import logger

    warnings: list[str] = []
    sink_id = logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
    try:
        parser = AgyEntryParser(UnreadRows())
        entries = parser.entries(
            (
                FileRow(
                    100,
                    150,
                    {
                        "step_index": 10,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-03-01T08:00:00+08:00",
                        "tool_calls": [{"name": "list_available_tools"}],
                    },
                ),
            )
        )
        assert len(entries) == 1 and isinstance(entries[0], ToolCall)
        assert entries[0].tool_input == {}
        assert warnings == []

        bad_entries = AgyEntryParser(UnreadRows()).entries(
            (
                FileRow(
                    120,
                    160,
                    {
                        "step_index": 11,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "tool_calls": [{"name": "broken", "args": "not-a-dict"}],
                    },
                ),
            )
        )
        assert bad_entries == ()
        assert any("PLANNER_RESPONSE.tool_call" in msg for msg in warnings)

        # 2) GENERIC.status='CANCELED' maps to ToolStatus.ABORTED, 3) '+08:00' normalizes to UTC.
        gen_entries = parser.entries(
            (
                FileRow(
                    200,
                    260,
                    {
                        "step_index": 11,
                        "type": "GENERIC",
                        "status": "CANCELED",
                        "created_at": "2026-03-01T08:00:01+08:00",
                        "content": "Completed At: 2026-03-01T08:00:05+08:00\nCancelled.",
                    },
                ),
            )
        )
        assert len(gen_entries) == 1 and isinstance(gen_entries[0], ToolResult)
        assert gen_entries[0].status is ToolStatus.ABORTED
        assert gen_entries[0].at == "2026-03-01T00:00:05+00:00"
    finally:
        logger.remove(sink_id)

    conn = sqlite3.connect(tmp_path / "agy.db")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    _ = TimelineStoreV4().append_item(
        conn,
        TimelineItemWrite(
            item_id="agy:utc-check",
            turn_id="t1",
            kind=TimelineItemKind.TOOL_CALL_OUTPUT,
            status=TimelineItemStatus.COMPLETED,
            payload="ok",
            created_at=gen_entries[0].at,
            meta=TimelineItemMeta(harness=Harness.ANTIGRAVITY),
        ),
    )
    conn.commit()
    conn.close()


def test_timeline_v4_deep_pagination_5000_plus_rows(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "agent.db")
    _ = conn.executescript(AGENT_DB.ddl)
    store = TimelineStoreV4()
    total_rows = 5200
    _ = conn.execute("BEGIN")
    for idx in range(1, total_rows + 1):
        _ = store.append_item(
            conn,
            TimelineItemWrite(
                item_id=f"deep:{idx:06d}",
                turn_id=f"t:{(idx - 1) // 4:05d}",
                kind=TimelineItemKind.ASSISTANT_MESSAGE
                if idx % 2 == 0
                else TimelineItemKind.USER_MESSAGE,
                status=TimelineItemStatus.COMPLETED,
                payload=f"row-{idx}",
                created_at=_stamp(idx),
                meta=TimelineItemMeta(harness=Harness.CLAUDE_CODE),
            ),
        )
    conn.commit()

    tracemalloc.start()
    seen_back: list[str] = []
    before_seq: int | None = None
    while True:
        page = store.read_page(conn, before_seq=before_seq, limit=128)
        seen_back.extend(item.item_id for item in page.items)
        if page.next_before_seq is None:
            break
        before_seq = page.next_before_seq

    seen_fwd: list[str] = []
    after_seq = 0
    while True:
        page = store.read_page(conn, after_seq=after_seq, limit=128)
        seen_fwd.extend(item.item_id for item in page.items)
        if page.next_after_seq is None:
            break
        after_seq = page.next_after_seq
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert len(seen_back) == total_rows
    assert len(set(seen_back)) == total_rows
    assert len(seen_fwd) == total_rows
    assert set(seen_back) == set(seen_fwd)
    assert peak_bytes < 64 * 1024 * 1024
    conn.close()
