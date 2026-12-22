import json
from pathlib import Path

import httpx

from base.api_contracts.external_bridge.wire import BridgePayload, BridgeProjection
from base.lm.harness.antigravity.rpc import AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession


def _projections(payloads: list[BridgePayload]) -> list[BridgeProjection]:
    return [p for p in payloads if isinstance(p, BridgeProjection)]


def _kinds(payloads: list[BridgePayload]) -> list[str]:
    return [p.item.kind for p in _projections(payloads)]


def test_antigravity_record_holds_user_inputs_until_planner_starts_or_error(
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    u1: dict[str, object] = {
        "step_index": 10,
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-21T18:37:11Z",
        "clientMessageId": "op-1",
        "content": "<USER_REQUEST>first queued</USER_REQUEST>",
    }
    u2: dict[str, object] = {
        "step_index": 12,
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-21T18:39:26Z",
        "clientMessageId": "op-2",
        "content": "<USER_REQUEST>second queued</USER_REQUEST>",
    }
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
    _ = record.write_text("".join(json.dumps(r) + "\n" for r in (u1, sys_msg, u2)))
    reader = AntigravityRecord(record, "cascade-example")

    # Without a subsequent PLANNER_RESPONSE (or live step > 10), both USER_INPUT rows stay held.
    assert _kinds(reader.read(live_planner_step=9)) == ["system_note"]
    assert reader.read(live_planner_step=10) == []

    # A live RPC PLANNER_RESPONSE starting at step 13 releases both queued inputs in FIFO order
    # before transcript_full.jsonl flushes the completed PLANNER_RESPONSE row.
    released = _projections(reader.read(live_planner_step=13))
    assert [(p.item.payload, p.input_key) for p in released] == [
        ("first queued", "op-1"),
        ("second queued", "op-2"),
    ]

    # When the completed PLANNER_RESPONSE finally hits the transcript, nothing duplicates.
    with record.open("a") as stream:
        _ = stream.write(json.dumps(planner) + "\n")
    assert _kinds(reader.read(live_planner_step=13)) == ["assistant_message"]

    # Trailing USER_INPUT followed by ERROR_MESSAGE flushes cleanly so failed turns are never lost.
    u3: dict[str, object] = {
        "step_index": 14,
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-21T18:45:00Z",
        "clientMessageId": "op-3",
        "content": "<USER_REQUEST>fails</USER_REQUEST>",
    }
    err: dict[str, object] = {
        "step_index": 15,
        "type": "ERROR_MESSAGE",
        "status": "DONE",
        "created_at": "2026-12-21T18:45:01Z",
        "error": "Individual quota reached.",
    }
    with record.open("a") as stream:
        _ = stream.write(json.dumps(u3) + "\n" + json.dumps(err) + "\n")
    failed = _projections(reader.read())
    assert [(p.item.kind, p.input_key) for p in failed] == [
        ("user_message", "op-3"),
        ("system_note", None),
    ]


def test_antigravity_record_releases_history_followed_by_a_planner(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    rows: list[dict[str, object]] = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:00Z",
            "content": "<USER_REQUEST>historical</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:01Z",
            "content": "done",
            "tool_calls": [],
        },
    ]
    _ = record.write_text("".join(json.dumps(r) + "\n" for r in rows))
    first = AntigravityRecord(record, "cascade-example").read()
    assert _kinds(first) == ["user_message", "assistant_message"]
    # A restarted Bridge reads the same record and produces the same events.
    assert AntigravityRecord(record, "cascade-example").read(live_planner_step=1) == first


async def test_session_observe_tracks_started_planner_step_index_with_offset() -> None:
    server = AntigravityServer("127.0.0.1:4120", "fixture-csrf")
    fail_summaries = False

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
                json={
                    "steps": [
                        {
                            "type": "CORTEX_STEP_TYPE_USER_INPUT",
                            "status": "CORTEX_STEP_STATUS_DONE",
                        },
                        {
                            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                            "status": "CORTEX_STEP_STATUS_GENERATING",
                        },
                    ]
                },
            )
        raise AssertionError(f"Unexpected RPC method {method}")

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("running", frozenset())
        # step_offset = 120 - 100 = 20; generating PLANNER_RESPONSE is at index 1 -> 21.
        assert session.last_planner_step_index == 21
        fail_summaries = True
        assert await session.observe() == ("unavailable", frozenset())
        assert session.last_planner_step_index is None
