"""The model and effort that the Bridge reports for an Antigravity session."""

import json
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvents,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.tests.antigravity_fixture import read_record

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="cascade-example",
)


class _EventHost:
    def __init__(self) -> None:
        self.events: list[BridgeEvents] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == BRIDGE_EVENTS
        batch = BridgeEvents.model_validate_json(request.content)
        self.events.append(batch)
        return httpx.Response(204)


def test_antigravity_record_takes_model_and_effort_from_the_last_reply(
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
    reader = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    _ = read_record(reader)
    assert (reader.last_model, reader.last_effort) == ("gemini-4-argon", "xhigh")
    assert reader.at_end


def _last_model(payloads: list[object]) -> tuple[str | None, str | None]:
    statuses = [p for p in payloads if isinstance(p, BridgeStatus)]
    return statuses[-1].model, statuses[-1].reasoning_effort


async def _publish_once(
    bridge: BridgeClient,
    record: Path,
    host: _EventHost,
    *,
    sender: AttachedSender | None = None,
) -> tuple[AttachedSender, list[object]]:
    async def send(_text: str, _key: str) -> None:
        return None

    async def observe() -> tuple[AttachedRunStatus, Mapping[int, str]]:
        return "idle", {}

    host.events.clear()
    active = (
        sender
        if sender is not None
        else AttachedSender(
            bridge,
            record.parent / "uploads",
            AntigravityRecord(record, session_id=_BINDING.native_session_id),
            send,
            observe,
        )
    )
    await active.publish_projection("idle")
    return active, [ev for batch in host.events for ev in batch.events]


async def test_antigravity_reports_the_model_again_after_a_restart_and_a_switch(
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

    host = _EventHost()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        bridge = BridgeClient(
            BridgeHost("https://host.example/bridge/v1", lambda: "fixture-daemon", http),
            _BINDING,
            Path("/fixture-home"),
        )
        _, first_payloads = await _publish_once(bridge, record, host)
        assert _last_model(first_payloads) == ("gemini-4-neon", "high")

        restarted, restarted_payloads = await _publish_once(bridge, record, host)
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
        _, switch_payloads = await _publish_once(bridge, record, host, sender=restarted)
        assert _last_model(switch_payloads) == ("gemini-pro-orchestrator", None)
