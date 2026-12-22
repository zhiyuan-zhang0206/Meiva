"""Tests for Antigravity Bridge model, effort, usage projection, and usage backfill."""

import json
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvents,
    BridgeProjection,
    BridgeStatus,
    BridgeUsage,
)
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.state import BridgeState, Checkpoint, open_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
    generation=2,
    provider="antigravity",
    native_session_id="cascade-example",
)


class _EventHost:
    def __init__(self, *, watermark: int = 0) -> None:
        self.events: list[BridgeEvents] = []
        self.watermark = watermark

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == BRIDGE_EVENTS
        batch = BridgeEvents.model_validate_json(request.content)
        self.events.append(batch)
        self.watermark = batch.events[-1].seq
        return httpx.Response(200, json={"watermark": self.watermark})


def test_antigravity_record_projects_model_effort_and_usage_excluding_checkpoint(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.jsonl"
    first_row = json.dumps(
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 1000,
            "cache_read_tokens": 500,
            "output_tokens": 120,
            "thinking_tokens": 45,
            "content": "First answer.",
            "tool_calls": [],
        }
    )
    checkpoint_row = json.dumps(
        {
            "step_index": 2,
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:05Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 9999,
            "output_tokens": 999,
        }
    )
    second_row = json.dumps(
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:10Z",
            "model": "gemini-4-argon-xhigh",
            "input_tokens": 200,
            "output_tokens": 80,
            "content": "Second answer.",
            "tool_calls": [],
        }
    )
    line1 = first_row + "\n"
    line2 = checkpoint_row + "\n"
    line3 = second_row + "\n"
    _ = record.write_text(line1 + line2 + line3)
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    reader = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    point, payloads, _ = reader.read(state.checkpoint())
    usages = [p for p in payloads if isinstance(p, BridgeUsage)]
    assert [
        (
            u.call_id,
            u.occurred_at,
            u.model,
            u.input_tokens,
            u.output_tokens,
            u.cache_read_tokens,
            u.reasoning_tokens,
        )
        for u in usages
    ] == [
        (
            f"agy:{_BINDING.native_session_id}:0",
            "2026-12-21T18:00:00+00:00",
            "gemini-4-neon-high",
            1500,
            120,
            500,
            45,
        ),
        (
            f"agy:{_BINDING.native_session_id}:{len(line1.encode()) + len(line2.encode())}",
            "2026-12-21T18:00:10+00:00",
            "gemini-4-argon-xhigh",
            200,
            80,
            None,
            0,
        ),
    ]
    assert (reader.last_model, reader.last_effort) == ("gemini-4-argon", "xhigh")
    assert point.usage_offset == record.stat().st_size


def _usage_ids(payloads: list[object]) -> list[str]:
    return [p.call_id for p in payloads if isinstance(p, BridgeUsage)]


def _last_model(payloads: list[object]) -> tuple[str | None, str | None]:
    statuses = [p for p in payloads if isinstance(p, BridgeStatus)]
    return statuses[-1].model, statuses[-1].reasoning_effort


async def _publish_once(
    bridge: BridgeClient,
    state: BridgeState,
    record: Path,
    host: _EventHost,
    *,
    sender: AttachedSender | None = None,
) -> tuple[AttachedSender, list[object]]:
    async def send(_text: str, _key: str) -> None:
        return None

    async def observe() -> tuple[AttachedRunStatus, frozenset[str]]:
        return "idle", frozenset()

    host.events.clear()
    active = (
        sender
        if sender is not None
        else AttachedSender(
            bridge,
            state,
            AntigravityRecord(record, session_id=_BINDING.native_session_id),
            send,
            observe,
        )
    )
    await active.publish_projection("idle")
    return active, [ev.payload for batch in host.events for ev in batch.events]


async def test_antigravity_backfills_uncounted_usage_and_tracks_live_model_switches(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.jsonl"
    row1 = json.dumps(
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 300,
            "cache_read_tokens": 100,
            "output_tokens": 50,
            "content": "Historical reply.",
            "tool_calls": [],
        }
    )
    _ = record.write_text(row1 + "\n")
    stat = record.stat()
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    # The whole record is read, and none of its usage is counted yet.
    state.stage(
        Checkpoint(
            offset=stat.st_size,
            file_id=f"{stat.st_dev}:{stat.st_ino}",
            anchor=sha256(record.read_bytes()[-4096:]).hexdigest(),
            seq=10,
            status="idle",
        ),
        (),
    )

    host = _EventHost(watermark=10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        bridge = BridgeClient(
            BridgeHost("https://host.example/bridge/v1", lambda: "fixture-daemon", http), _BINDING
        )
        _, first_payloads = await _publish_once(bridge, state, record, host)
        assert not any(isinstance(p, BridgeProjection) for p in first_payloads)
        assert _usage_ids(first_payloads) == [f"agy:{_BINDING.native_session_id}:0"]
        assert _last_model(first_payloads) == ("gemini-4-neon", "high")
        assert state.checkpoint().usage_offset == stat.st_size

        restarted, restarted_payloads = await _publish_once(bridge, state, record, host)
        assert _usage_ids(restarted_payloads) == []
        assert _last_model(restarted_payloads) == ("gemini-4-neon", "high")

        row2 = json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-21T18:01:00Z",
                "model": "gemini-pro-orchestrator",
                "input_tokens": 500,
                "output_tokens": 25,
                "content": "Switched model.",
                "tool_calls": [],
            }
        )
        with record.open("a") as stream:
            _ = stream.write(row2 + "\n")
        _, switch_payloads = await _publish_once(bridge, state, record, host, sender=restarted)
        assert _last_model(switch_payloads) == ("gemini-pro-orchestrator", None)
        assert _usage_ids(switch_payloads) == [f"agy:{_BINDING.native_session_id}:{stat.st_size}"]
