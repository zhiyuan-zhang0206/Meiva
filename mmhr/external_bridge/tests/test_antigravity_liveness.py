"""Connect step and summary evidence through the attached Antigravity status path."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.transport.external_bridge import (
    BridgeBinding,
    BridgeEvents,
    BridgeStatus,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AntigravityServer
from mmhr.external_bridge.core.antigravity_record import AntigravityRecord
from mmhr.external_bridge.core.antigravity_session import AntigravitySession
from mmhr.external_bridge.core.attached_sender import AttachedSender
from mmhr.external_bridge.core.bridge_client import BridgeClient, BridgeHost

_CASCADE = "cascade-example"
_SERVER = AntigravityServer("127.0.0.1:4110", "fixture-csrf")
_IDLE = "CASCADE_RUN_STATUS_IDLE"
_STARTED = "2026-12-30T05:59:00Z"
_FIRE = "2026-12-30T05:59:08Z"


async def _connect() -> AntigravityServer:
    return _SERVER


def _child(parent: str, status: str = _IDLE, **signals: object) -> dict[str, object]:
    return {
        "status": status,
        "killed": False,
        "trajectoryMetadata": {"parentConversationId": parent},
        **signals,
    }


class Connect:
    def __init__(self) -> None:
        self.summaries: dict[str, object] = {
            _CASCADE: {"status": _IDLE, "hasRunningSubagents": True, "notFullyIdle": True},
            "worker": _child(_CASCADE, "CASCADE_RUN_STATUS_RUNNING"),
            "timer": _child(_CASCADE, backgroundTaskCount=1, notFullyIdle=True),
            "holder": _child(_CASCADE, hasRunningSubagents=True, notFullyIdle=True),
            "command": _child("holder", backgroundTaskCount=1, notFullyIdle=True),
            "settled": _child(_CASCADE),
            "killed": {**_child(_CASCADE, "CASCADE_RUN_STATUS_RUNNING"), "killed": True},
        }
        self.steps: dict[str, list[dict[str, object]]] = {
            "timer": [
                {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_RUNNING",
                    "taskDetails": {
                        "id": "timer/task-2",
                        "title": "timer",
                        "movedToBackgroundAt": _STARTED,
                    },
                    "generic": {
                        "result": {
                            "payload": {
                                "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
                                "mode": "timer",
                                "fireTime": _FIRE,
                            }
                        }
                    },
                }
            ],
            "command": [
                {
                    "type": "CORTEX_STEP_TYPE_GENERIC",
                    "status": "CORTEX_STEP_STATUS_RUNNING",
                    "taskDetails": {
                        "id": "command/task-2",
                        "title": "Background sleep",
                        "movedToBackgroundAt": _STARTED,
                    },
                    "generic": {"args": {"CommandLine": "sleep 15"}},
                }
            ],
        }
        self.probes: list[str] = []
        self.unreadable: set[str] = set()
        self.unavailable = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "GetAllCascadeTrajectories":
            if self.unavailable:
                return httpx.Response(503)
            return httpx.Response(200, json={"trajectorySummaries": self.summaries})
        assert method == "GetCascadeTrajectorySteps"
        raw = object_of(json.loads, request.content)
        assert is_object_dict(raw)
        cid = raw.get("cascadeId")
        assert isinstance(cid, str)
        self.probes.append(cid)
        if cid in self.unreadable:
            return httpx.Response(503)
        return httpx.Response(200, json={"steps": self.steps.get(cid, [])})


async def test_bridge_projects_connect_tasks_and_their_descendant_owners(tmp_path: Path) -> None:
    fake = Connect()
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)) as client:
        session = AntigravitySession(_CASCADE, client, _connect, server=_SERVER)
        assert await session.observe() == ("idle", {})
        assert set(fake.probes) == {_CASCADE, "timer", "command"}
        status = await _publish_status(session, tmp_path)
        assert (status.status, status.working) == ("idle", False)
        _assert_task_tree(status)

        fake.unreadable.add("command")
        assert await session.observe() == ("idle", {})
        assert {item.item_id for item in session.background_items} >= {
            "holder",
            "command",
            "unverified:command",
            "timer/task-2",
        }

        fake.unreadable.clear()
        fake.steps["command"][0].update(
            {
                "status": "CORTEX_STEP_STATUS_CANCELED",
                "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                "runCommand": {"commandLine": "sleep 15", "exitCode": -1},
            }
        )
        fake.summaries["timer"] = _child(_CASCADE)
        fake.summaries["holder"] = _child(_CASCADE)
        assert await session.observe() == ("idle", {})
        assert [item.item_id for item in session.background_items] == ["worker"]

        fake.unavailable = True
        assert await session.observe() == ("unavailable", None)
        assert session.background_items == ()


def _assert_task_tree(status: BridgeStatus) -> None:
    items = {item.item_id: item for item in status.background_items or ()}
    assert {
        item.item_id: (item.parent_id, item.working)
        for item in items.values()
        if item.kind == "agent"
    } == {
        "worker": (None, True),
        "timer": (None, False),
        "holder": (None, False),
        "command": ("holder", False),
    }
    timer = items["timer/task-2"]
    assert (timer.kind, timer.parent_id, timer.scheduled_at) == (
        "schedule",
        "timer",
        datetime.fromisoformat(_FIRE).timestamp(),
    )
    command = items["command/task-2"]
    assert (command.kind, command.parent_id, command.started_at) == (
        "command",
        "command",
        datetime(2026, 12, 30, 5, 59, tzinfo=UTC).timestamp(),
    )


async def _publish_status(session: AntigravitySession, tmp_path: Path) -> BridgeStatus:
    seen: list[BridgeStatus] = []

    def receive(request: httpx.Request) -> httpx.Response:
        batch = BridgeEvents.model_validate_json(request.content)
        seen.extend(event for event in batch.events if isinstance(event, BridgeStatus))
        return httpx.Response(204)

    async def send(_text: str, _key: str) -> None:
        raise AssertionError("Observation must not write to the Cascade")

    async def observe() -> tuple[AttachedRunStatus, Mapping[int, str]]:
        return "idle", {}

    binding = BridgeBinding(
        agent_uuid=UUID("0190a000-0000-7000-8000-000000000003"),
        binding_id="c" * 32,
        provider="antigravity",
        native_session_id=_CASCADE,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        bridge = BridgeClient(
            BridgeHost("https://host.example/bridge/v1", lambda: "tok", client), binding, tmp_path
        )
        sender = AttachedSender(
            bridge,
            tmp_path,
            AntigravityRecord(tmp_path / "missing.jsonl", _CASCADE),
            send,
            observe,
            background_work=lambda: session.background_items,
        )
        await sender.publish_projection("idle")
    [status] = seen
    return status


async def test_old_waiting_summary_is_idle_and_canceling_is_running() -> None:
    fake = Connect()
    fake.summaries = {_CASCADE: {"status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS"}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)) as client:
        session = AntigravitySession(_CASCADE, client, _connect, server=_SERVER)
        assert await session.observe() == ("idle", {})
        fake.summaries[_CASCADE] = {"status": "CASCADE_RUN_STATUS_CANCELING"}
        assert await session.observe() == ("running", {})


async def test_parent_armed_timer_is_background_in_an_idle_cascade() -> None:
    fake = Connect()
    fake.summaries = {_CASCADE: {"status": _IDLE, "stepCount": 1, "backgroundTaskCount": 1}}
    fake.steps[_CASCADE] = fake.steps["timer"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)) as client:
        session = AntigravitySession(_CASCADE, client, _connect, server=_SERVER)
        assert await session.observe() == ("idle", {})
        [timer] = session.background_items
        assert (timer.kind, timer.parent_id) == ("schedule", None)
