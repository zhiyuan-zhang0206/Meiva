import json
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeProjection
from base.lm.harness.antigravity.rpc import AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.state import open_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
    generation=2,
    provider="antigravity",
    native_session_id="cascade-example",
)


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
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    reader = AntigravityRecord(record, "cascade-example")

    # Without a subsequent PLANNER_RESPONSE (or live step > 10), both USER_INPUT rows stay held.
    point, payloads, openings = reader.read(state.checkpoint(), live_planner_step=9)
    assert [p.item.kind for p in payloads if isinstance(p, BridgeProjection)] == ["system_note"]
    assert openings == []

    # Restarting at the checkpoint preserves the trailing held USER_INPUT rows.
    restarted = AntigravityRecord(record, "cascade-example")
    point, payloads, openings = restarted.read(point, live_planner_step=10)
    assert payloads == [] and openings == []

    # A live RPC PLANNER_RESPONSE starting at step 13 releases both queued inputs in FIFO order
    # before transcript_full.jsonl flushes the completed PLANNER_RESPONSE row.
    point, payloads, openings = restarted.read(point, live_planner_step=13)
    assert [p.item.payload for p in payloads if isinstance(p, BridgeProjection)] == [
        "first queued",
        "second queued",
    ]
    assert [o.native_key for o in openings] == ["op-1", "op-2"]

    # When the completed PLANNER_RESPONSE finally hits the transcript, nothing duplicates.
    with record.open("a") as stream:
        _ = stream.write(json.dumps(planner) + "\n")
    point, payloads, openings = restarted.read(point, live_planner_step=13)
    assert [p.item.kind for p in payloads if isinstance(p, BridgeProjection)] == [
        "assistant_message"
    ]
    assert openings == []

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
    _, payloads, openings = restarted.read(point)
    assert [p.item.kind for p in payloads if isinstance(p, BridgeProjection)] == [
        "user_message",
        "system_note",
    ]
    assert [o.native_key for o in openings] == ["op-3"]


def test_antigravity_record_warmup_flushes_history_with_following_planner(tmp_path: Path) -> None:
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
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    first = AntigravityRecord(record, "cascade-example")
    point, payloads, _ = first.read(state.checkpoint())
    assert [p.item.kind for p in payloads if isinstance(p, BridgeProjection)] == [
        "user_message",
        "assistant_message",
    ]
    restarted = AntigravityRecord(record, "cascade-example")
    _, replay_payloads, replay_openings = restarted.read(point, live_planner_step=1)
    assert replay_payloads == [] and replay_openings == []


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
