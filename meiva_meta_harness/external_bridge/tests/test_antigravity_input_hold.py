import json
import tracemalloc
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.external_bridge.wire import BridgePayload, BridgeProjection
from base.lm.harness.antigravity.rpc import AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import (
    AntigravityRecord,
    DescendantTranscriptTracker,
    KnownInputs,
)
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.inline_media import (
    MAX_SOURCE_IMAGE_BYTES,
    read_media_file,
)
from meiva_meta_harness.external_bridge.tests.antigravity_fixture import (
    INPUT_ROW_KEYS,
    input_row,
    input_step,
    planner_row,
    planner_step,
    read_record,
    steps_from,
    write_rows,
)


def _projections(payloads: list[BridgePayload]) -> list[BridgeProjection]:
    return [p for p in payloads if isinstance(p, BridgeProjection)]


def _kinds(payloads: list[BridgePayload]) -> list[str]:
    return [p.item.kind for p in _projections(payloads)]


def test_antigravity_record_holds_user_inputs_until_planner_starts_or_error(
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    u1 = input_row(10, "first queued", created_at="2026-12-21T18:37:11Z")
    u2 = input_row(12, "second queued", created_at="2026-12-21T18:39:26Z")
    sys_msg: dict[str, object] = {
        "step_index": 11,
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-12-21T18:40:44Z",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-12-21T18:40:44Z sender=cascade/task-1 "
            'priority=MESSAGE_PRIORITY_HIGH content=Task id "cascade/task-1" finished\n'
            "</SYSTEM_MESSAGE>"
        ),
    }
    planner: dict[str, object] = {
        "step_index": 13,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-12-21T18:40:44Z",
        "content": "Handling both.",
        "tool_calls": [],
    }
    write_rows(record, u1, sys_msg, u2)
    ids = {10: "op-1", 12: "op-2", 14: "op-3"}
    reader = AntigravityRecord(record, "cascade-example")

    # Without a subsequent PLANNER_RESPONSE (or live step > 10), both USER_INPUT rows stay held.
    assert _kinds(read_record(reader, ids, live_planner_step=9)) == ["system_note"]
    assert read_record(reader, ids, live_planner_step=10) == []

    # A live RPC PLANNER_RESPONSE starting at step 13 releases both queued inputs in FIFO order
    # before transcript_full.jsonl flushes the completed PLANNER_RESPONSE row.
    released = _projections(read_record(reader, ids, live_planner_step=13))
    assert [(p.item.payload, p.input_key) for p in released] == [
        ("first queued", "op-1"),
        ("second queued", "op-2"),
    ]

    # When the completed PLANNER_RESPONSE finally hits the transcript, nothing duplicates.
    with record.open("a") as stream:
        _ = stream.write(json.dumps(planner) + "\n")
    assert _kinds(read_record(reader, ids, live_planner_step=13)) == ["assistant_message"]

    # Trailing USER_INPUT followed by ERROR_MESSAGE flushes cleanly so failed turns are never lost.
    u3 = input_row(14, "fails", created_at="2026-12-21T18:45:00Z")
    err: dict[str, object] = {
        "step_index": 15,
        "type": "ERROR_MESSAGE",
        "status": "DONE",
        "created_at": "2026-12-21T18:45:01Z",
        "error": "Individual quota reached.",
    }
    write_rows(record, u3, err)
    failed = _projections(read_record(reader, ids))
    assert [(p.item.kind, p.input_key) for p in failed] == [
        ("user_message", "op-3"),
        ("system_note", None),
    ]


def test_antigravity_record_releases_history_followed_by_a_planner(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    write_rows(record, input_row(0, "historical"), planner_row(1))
    first = read_record(AntigravityRecord(record, "cascade-example"))
    assert _kinds(first) == ["user_message", "assistant_message"]
    # A restarted Bridge reads the same record and produces the same events.
    assert read_record(AntigravityRecord(record, "cascade-example"), live_planner_step=1) == first


def test_the_record_names_no_sender_of_an_input(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    row = input_row(0, "typed", media=[{"mime_type": "image/png", "uri": "/missing"}])
    assert set(row) == INPUT_ROW_KEYS
    with pytest.raises(AssertionError):
        write_rows(record, {**row, "clientMessageId": "op-1"})
    # A key that the real file lacks is not read, so a sample that adds one proves nothing.
    _ = record.write_text(json.dumps({**row, "clientMessageId": "op-1"}) + "\n")
    write_rows(record, planner_row(1))
    reader = AntigravityRecord(record, "cascade-example")
    assert [p.input_key for p in _projections(read_record(reader))] == [None, None]


async def test_session_observe_takes_message_ids_from_the_steps_by_index() -> None:
    server = AntigravityServer("127.0.0.1:4121", "fixture-csrf")
    steps = [input_step("op-1"), input_step(), input_step("op-3")]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetAllCascadeTrajectories"):
            summary = {"status": "CASCADE_RUN_STATUS_IDLE", "stepCount": len(steps)}
            return httpx.Response(200, json={"trajectorySummaries": {"cascade-example": summary}})
        return httpx.Response(200, json={"steps": steps})

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("idle", {0: "op-1", 2: "op-3"})


async def test_session_observe_tracks_started_planner_step_index_with_offset() -> None:
    server = AntigravityServer("127.0.0.1:4120", "fixture-csrf")
    fail_summaries = False
    generating = planner_step("CORTEX_STEP_STATUS_GENERATING")
    steps = [input_step()] * 21 + [generating] + [input_step()] * 98

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "GetAllCascadeTrajectories":
            if fail_summaries:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "trajectorySummaries": {
                        "cascade-example": {
                            "status": "CASCADE_RUN_STATUS_RUNNING",
                            "stepCount": 120,
                        }
                    }
                },
            )
        if method == "GetCascadeTrajectorySteps":
            return httpx.Response(
                200,
                json=steps_from(
                    steps, TypeAdapter(dict[str, object]).validate_json(request.content)
                ),
            )
        raise AssertionError(f"Unexpected RPC method {method}")

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("running", {})
        # The first read covers every step; the planner is at index 21, inside the tail window.
        assert session.last_planner_step_index == 21
        fail_summaries = True
        assert await session.observe() == ("unavailable", None)
        assert session.last_planner_step_index is None


def test_read_media_file_streams_without_16mib_buffer_and_enforces_limit(tmp_path: Path) -> None:
    image = tmp_path / "multi_chunk.bin"
    payload = b"x" * (200 * 1024)
    _ = image.write_bytes(payload)

    tracemalloc.start()
    loaded = read_media_file(image, media_root=tmp_path)
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert loaded == payload
    assert peak < 1024 * 1024

    oversized = tmp_path / "oversized.bin"
    with oversized.open("wb") as handle:
        _ = handle.truncate(MAX_SOURCE_IMAGE_BYTES + 1)
    assert read_media_file(oversized, media_root=tmp_path) is None

    empty = tmp_path / "empty.bin"
    _ = empty.write_bytes(b"")
    assert read_media_file(empty, media_root=tmp_path) is None


def test_antigravity_record_and_descendant_tracker_stream_giant_line_bounded(
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "transcript_full.jsonl"
    giant = "G" * (5 * 1024 * 1024)
    rows: list[dict[str, object]] = [
        input_row(0, "start", created_at="2026-12-21T18:00:00Z"),
        planner_row(1, "ok", created_at="2026-12-21T18:00:01Z"),
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:02Z",
            "content": giant,
            "tool_calls": [],
        },
        *[
            planner_row(3 + idx, "m" * 2048, created_at="2026-12-21T18:00:03Z")
            for idx in range(2500)
        ],
    ]
    write_rows(record_path, *rows)
    bound = record_path.stat().st_size
    assert bound > 10 * 1024 * 1024

    tracemalloc.start()
    rec = AntigravityRecord(record_path, "cascade-giant")
    seen_payloads = 0
    while not rec.at_end:
        seen_payloads += len(rec.read(inputs=KnownInputs(through=bound)))
    rec_cur, rec_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert seen_payloads == 2503
    assert rec_cur < 2 * 1024 * 1024
    assert rec_peak < 24 * 1024 * 1024

    tracemalloc.start()
    tracker = DescendantTranscriptTracker()
    assert tracker.probe("child-giant", record_path, now=1.0) == (False, False, ())
    tr_cur, tr_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert tr_cur < 512 * 1024
    assert tr_peak < 24 * 1024 * 1024
