import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    PAIRING_HEADER,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgeProjection,
    BridgeProjectionReset,
    BridgePull,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.antigravity.rpc import AgySubagentInfo, AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient
from meiva_meta_harness.external_bridge.core.state import open_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
    generation=2,
    provider="antigravity",
    native_session_id="cascade-example",
)
_ITEM = BridgeInboxItem(
    inbox_id=2, operation_id="unique-op", content="Please review", delivery_mode=InboxDelivery.STEER
)


class _Host:
    requests: list[BridgeAck]
    events: list[BridgeEvents]
    pulls: list[int]
    drop_ack_reply: bool
    watermark: int

    def __init__(self) -> None:
        self.requests = []
        self.events = []
        self.pulls = []
        self.drop_ack_reply = False
        self.watermark = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers[PAIRING_HEADER] == "fixture-pairing"
        assert request.headers["Authorization"] == "Bearer fixture-daemon"
        match request.url.path:
            case str(path) if path == BRIDGE_HINTS:
                assert request.url.params["generation"] == str(_BINDING.generation)
                hint = BridgeHint(
                    binding_id=_BINDING.binding_id,
                    generation=_BINDING.generation,
                    inbox_watermark=_ITEM.inbox_id,
                    event_watermark=self.watermark,
                )
                return httpx.Response(200, text=f"data: {hint.model_dump_json()}\n\n")
            case str(path) if path == BRIDGE_PULL:
                query = BridgePull.model_validate_json(request.content)
                self.pulls.append(query.cursor)
                assert query.agent_uuid == _BINDING.agent_uuid
                page = BridgePage(items=[_ITEM], next_cursor=None)
                return httpx.Response(200, content=page.model_dump_json())
            case str(path) if path == BRIDGE_ACK:
                ack = BridgeAck.model_validate_json(request.content)
                assert ack.content == _ITEM.content
                assert ack.operation_id == _ITEM.operation_id
                assert ack.generation == _BINDING.generation
                self.requests.append(ack)
                if self.drop_ack_reply:
                    raise httpx.ReadTimeout("Host ACK response was lost")
                return httpx.Response(200, json={"already_acked": len(self.requests) > 1})
            case str(path) if path == BRIDGE_EVENTS:
                query = BridgeEvents.model_validate_json(request.content)
                self.events.append(query)
                if query.events[0].seq != self.watermark + 1:
                    return httpx.Response(
                        409, json={"code": "event_gap", "watermark": self.watermark}
                    )
                self.watermark = query.events[-1].seq
                return httpx.Response(200, json={"watermark": self.watermark})
            case _:
                raise AssertionError(request.url.path)


@contextmanager
def _sender(root: Path, http: httpx.AsyncClient) -> Generator[AttachedSender]:
    bridge = BridgeClient(
        "https://host.example/bridge/v1",
        _BINDING,
        lambda: "fixture-daemon",
        "fixture-pairing",
        http,
    )

    async def send(text: str, key: str) -> None:
        assert text == _ITEM.content
        with (root / "calls").open("a") as log:
            _ = log.write(f"{key}\n")

    async def observe() -> tuple[AttachedRunStatus, frozenset[str]]:
        return "idle", frozenset()

    state = open_state(root / "state.db", _BINDING, darwin=False)
    yield AttachedSender(bridge, state, AntigravityRecord(root / "record.jsonl"), send, observe)


async def test_lost_host_ack_retries_exactly_after_restart(tmp_path: Path) -> None:
    host = _Host()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            host.drop_ack_reply = True
            with pytest.raises(httpx.ReadTimeout):
                await sender.sweep(frozenset())
        host.drop_ack_reply = False
        with _sender(tmp_path, http) as restarted:
            await restarted.sweep(frozenset())
            (hint,) = [hint async for hint in restarted.bridge.hints()]
            assert hint.inbox_watermark == _ITEM.inbox_id
    (first, replay) = host.requests
    assert first == replay
    assert (tmp_path / "calls").read_text().splitlines() == [first.receipt.native_key]
    assert host.pulls == [0, 0]


async def test_uncertain_native_send_requires_evidence_before_ack(tmp_path: Path) -> None:
    host = _Host()
    calls: list[str] = []

    async def drop_reply(_text: str, key: str) -> None:
        calls.append(key)
        raise httpx.ReadTimeout("The app response was lost")

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            sender.send = drop_reply
            await sender.sweep(frozenset())
            await sender.sweep(frozenset())
            assert host.requests == []
            (key,) = calls
            await sender.sweep(frozenset({key}))
    (acked,) = host.requests
    assert calls == [acked.receipt.native_key]


async def test_projection_reconciles_from_host_watermark_after_local_checkpoint_loss(
    tmp_path: Path,
) -> None:
    host = _Host()
    host.watermark = 3
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            await sender.publish_projection("idle")
            assert sender.state.checkpoint().seq == 4
            await sender.publish_projection("idle")
            assert sender.state.pending(limit=10) == []
    assert [event.seq for batch in host.events for event in batch.events] == [1, 4, 5]
    assert isinstance(host.events[1].events[0].payload, BridgeProjectionReset)
    assert isinstance(host.events[-1].events[-1].payload, BridgeStatus)


def test_native_projection_waits_for_complete_rows_and_resets_on_replacement(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.jsonl"
    projection = AntigravityRecord(record)
    row = (
        '{"type":"PLANNER_RESPONSE","status":"DONE","content":"Selected native reply",'
        '"tool_calls":[],"created_at":"2026-12-20T08:00:00Z"}'
    )
    _ = record.write_text(row)
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    point = state.checkpoint()
    _, payloads, _ = projection.read(point)
    assert payloads == []
    with record.open("a") as stream:
        _ = stream.write("\n")
    point, payloads, _ = projection.read(point)
    (item,) = payloads
    assert isinstance(item, BridgeProjection)
    assert item.item.kind == "assistant_message"
    assert item.item.payload == "Selected native reply"
    assert item.item.user_facing is True
    state.stage(point, payloads)
    detached = tmp_path / "detached.jsonl"
    _ = detached.write_text(row.replace("Selected native reply", "A different reply") + "\n")
    _ = detached.replace(record)
    _, reset_payloads, _ = projection.read(replace(point, seq=state.checkpoint().seq))
    reset, replacement = reset_payloads
    assert isinstance(reset, BridgeProjectionReset)
    assert isinstance(replacement, BridgeProjection)
    assert replacement.position == item.position
    assert replacement.item.payload == "A different reply"


def _subagent_record_rows(child_id: str) -> list[dict[str, object]]:
    return [
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-21T08:00:00Z",
            "tool_calls": [
                {
                    "name": "invoke_subagent",
                    "args": {"Role": "Rollout Worker", "TypeName": "self", "Prompt": "Do X"},
                },
                {
                    "name": "send_message",
                    "args": {"Recipient": child_id, "Message": "Proceed"},
                },
                {
                    "name": "manage_subagents",
                    "args": {"Action": "list"},
                },
            ],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-21T08:00:01Z",
            "content": (
                "Created At: 2026-12-21T08:00:01Z\nCompleted At: 2026-12-21T08:00:01Z\n"
                f'Created the following subagent:\n{{"conversationId": "{child_id}"}}'
            ),
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 3,
            "created_at": "2026-12-21T08:00:02Z",
            "content": f'Message sent to "{child_id}".',
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 4,
            "created_at": "2026-12-21T08:00:03Z",
            "content": f'[{{"conversationId":"{child_id}","state":"running"}}]',
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "step_index": 5,
            "created_at": "2026-12-21T08:00:04Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                f"[Message] timestamp=2026-12-21T08:00:04Z sender={child_id} "
                "priority=MESSAGE_PRIORITY_HIGH content=Subagent finished task\n"
                "</SYSTEM_MESSAGE>"
            ),
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "step_index": 6,
            "created_at": "2026-12-21T08:00:05Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-21T08:00:05Z sender=cascade/task-9 "
                "priority=MESSAGE_PRIORITY_HIGH "
                'content=Task id "cascade/task-9" finished with result:\nDone\n'
                "</SYSTEM_MESSAGE>"
            ),
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "step_index": 7,
            "created_at": "2026-12-21T08:00:06Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-21T08:00:06Z sender=cascade/task-10 "
                "priority=MESSAGE_PRIORITY_HIGH content=Check progress\n"
                "</SYSTEM_MESSAGE>"
            ),
        },
        {
            "type": "CHECKPOINT",
            "status": "DONE",
            "step_index": 8,
            "created_at": "2026-12-21T08:00:07Z",
        },
    ]


def test_native_projection_includes_subagent_calls_and_outputs(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    child_id = "00000000-0000-4000-8000-00000000f013"
    _ = record.write_text(
        "\n".join(json.dumps(row) for row in _subagent_record_rows(child_id)) + "\n"
    )
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    _, payloads, _ = AntigravityRecord(record).read(state.checkpoint())
    items = [p.item for p in payloads if isinstance(p, BridgeProjection)]

    calls = [item for item in items if item.kind == "tool_call"]
    assert all(item.user_facing is False for item in calls)
    assert [c.source for c in calls] == ["invoke_subagent", "send_message", "manage_subagents"]
    assert json.loads(calls[0].payload) == {
        "Role": "Rollout Worker",
        "TypeName": "self",
        "Prompt": "Do X",
    }
    outputs = [item for item in items if item.kind == "tool_call_output"]
    assert child_id in outputs[0].payload
    assert f'Message sent to "{child_id}".' in outputs[1].payload
    assert '"state":"running"' in outputs[2].payload


def test_native_projection_tags_typed_system_notes(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    child_id = "00000000-0000-4000-8000-00000000f013"
    _ = record.write_text(
        "\n".join(json.dumps(row) for row in _subagent_record_rows(child_id)) + "\n"
    )
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    _, payloads, _ = AntigravityRecord(record).read(state.checkpoint())
    notes = [
        p.item for p in payloads if isinstance(p, BridgeProjection) and p.item.kind == "system_note"
    ]
    assert all(item.user_facing is False for item in notes)
    assert [(n.note_type, n.note_harness, n.source) for n in notes] == [
        ("subagent_message", "antigravity", f"subagent:{child_id}"),
        ("background_task", "antigravity", "background_task"),
        ("scheduled_wake", "antigravity", "scheduled_wake"),
        ("compact_summary", "antigravity", None),
    ]
    assert notes[0].payload == "status:Subagent finished task"


async def test_session_observe_tracks_active_subagents_and_degrades_gracefully() -> None:
    server = AntigravityServer("127.0.0.1:4101", "fixture-csrf")
    trajectory_status = "CASCADE_RUN_STATUS_IDLE"

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": trajectory_status,
                "numTotalSteps": 1,
                "trajectory": {
                    "steps": [
                        {
                            "type": "CORTEX_STEP_TYPE_USER_INPUT",
                            "status": "CORTEX_STEP_STATUS_DONE",
                            "userInput": {"clientMessageId": "msg-1"},
                        }
                    ]
                },
            },
        )

    async def connect() -> AntigravityServer:
        return server

    list_calls = 0
    subagents: tuple[AgySubagentInfo, ...] = ()
    fail_list = False

    async def list_subagents(_srv: AntigravityServer, cascade: str) -> tuple[AgySubagentInfo, ...]:
        nonlocal list_calls
        list_calls += 1
        assert cascade == "cascade-example"
        if fail_list:
            raise RuntimeError("summary endpoint unavailable")
        return subagents

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession(
            "cascade-example",
            http,
            connect,
            server=server,
            list_subagents=list_subagents,
        )

        # Idle main trajectory + idle subagent -> idle
        subagents = (AgySubagentInfo(external_id="c1", running=False),)
        assert await session.observe() == ("idle", frozenset({"msg-1"}))
        assert list_calls == 1

        # Idle main trajectory + active direct subagent -> running
        subagents = (AgySubagentInfo(external_id="c1", running=True),)
        assert await session.observe() == ("running", frozenset({"msg-1"}))
        assert list_calls == 2

        # Idle main trajectory + active descendant workers -> running
        subagents = (AgySubagentInfo(external_id="c1", running=False, active_workers_count=2),)
        assert await session.observe() == ("running", frozenset({"msg-1"}))
        assert list_calls == 3

        # Subagent query error degrades cleanly to idle while keeping server handle
        fail_list = True
        assert await session.observe() == ("idle", frozenset({"msg-1"}))
        assert session.server is server
        assert list_calls == 4

        # Live main trajectory skips subagent query completely
        trajectory_status = "CASCADE_RUN_STATUS_RUNNING"
        assert await session.observe() == ("running", frozenset({"msg-1"}))
        assert list_calls == 4
