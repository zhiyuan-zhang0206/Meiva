import json
from collections.abc import Generator
from contextlib import contextmanager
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
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgeProjection,
    BridgePull,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.antigravity.rpc import AgySubagentInfo, AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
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
    down: bool

    def __init__(self) -> None:
        self.requests = []
        self.events = []
        self.pulls = []
        self.drop_ack_reply = False
        self.down = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer fixture-daemon"
        match request.url.path:
            case str(path) if path == BRIDGE_HINTS:
                hint = BridgeHint(
                    binding_id=_BINDING.binding_id,
                    inbox_watermark=_ITEM.inbox_id,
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
                assert ack.operation_id == _ITEM.operation_id
                self.requests.append(ack)
                if self.drop_ack_reply:
                    raise httpx.ReadTimeout("Host ACK response was lost")
                return httpx.Response(200, json={"already_acked": len(self.requests) > 1})
            case str(path) if path == BRIDGE_EVENTS:
                if self.down:
                    raise httpx.ConnectError("Host restarting")
                self.events.append(BridgeEvents.model_validate_json(request.content))
                return httpx.Response(204)
            case _:
                raise AssertionError(request.url.path)


@contextmanager
def _sender(root: Path, http: httpx.AsyncClient) -> Generator[AttachedSender]:
    bridge = BridgeClient(
        BridgeHost("https://host.example/bridge/v1", lambda: "fixture-daemon", http),
        _BINDING,
        Path("/fixture-home"),
    )

    async def send(text: str, key: str) -> None:
        assert text == _ITEM.content
        with (root / "calls").open("a") as log:
            _ = log.write(f"{key}\n")
        row = {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-20T08:00:00Z",
            "clientMessageId": key,
            "content": f"<USER_REQUEST>{text}</USER_REQUEST>",
        }
        with (root / "record.jsonl").open("a") as record:
            _ = record.write(json.dumps(row) + "\n")

    async def observe() -> tuple[AttachedRunStatus, frozenset[str]]:
        return "idle", frozenset()

    yield AttachedSender(
        bridge,
        root / "uploads",
        AntigravityRecord(root / "record.jsonl", session_id=_BINDING.native_session_id),
        send,
        observe,
    )


async def test_lost_host_ack_is_retried_after_restart_from_the_record(tmp_path: Path) -> None:
    host = _Host()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            host.drop_ack_reply = True
            with pytest.raises(httpx.ReadTimeout):
                await sender.sweep(frozenset())
        host.drop_ack_reply = False
        with _sender(tmp_path, http) as restarted:
            await restarted.publish_projection("idle")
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


async def test_events_the_host_could_not_take_are_sent_again(tmp_path: Path) -> None:
    host = _Host()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            host.down = True
            with pytest.raises(httpx.ConnectError):
                await sender.publish_projection("idle")
            host.down = False
            await sender.publish_projection("idle")
            await sender.publish_projection("idle")
    (batch,) = host.events
    (status,) = batch.events
    assert isinstance(status, BridgeStatus)


async def test_record_items_while_idle_repeat_the_status_that_closes_their_turn(
    tmp_path: Path,
) -> None:
    host = _Host()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            await sender.publish_projection("idle")
            # A whole turn ran between two sweeps, both of which saw the session idle.
            _ = (tmp_path / "record.jsonl").write_text(
                '{"type":"PLANNER_RESPONSE","status":"DONE","content":"Between sweeps",'
                '"tool_calls":[],"created_at":"2026-12-20T08:00:00Z"}\n'
            )
            await sender.publish_projection("idle")
    last = [event for batch in host.events for event in batch.events][-2:]
    assert isinstance(last[0], BridgeProjection)
    assert isinstance(last[-1], BridgeStatus)


def test_native_projection_waits_for_complete_rows_and_rereads_a_replaced_record(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.jsonl"
    projection = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    row = (
        '{"type":"PLANNER_RESPONSE","status":"DONE","content":"Selected native reply",'
        '"tool_calls":[],"created_at":"2026-12-20T08:00:00Z"}'
    )
    _ = record.write_text(row)
    assert projection.read() == []
    with record.open("a") as stream:
        _ = stream.write("\n")
    (item,) = projection.read()
    assert isinstance(item, BridgeProjection)
    assert item.item.kind == "assistant_message"
    assert item.item.payload == "Selected native reply"
    assert item.item.reply_mode == "bridge"
    detached = tmp_path / "detached.jsonl"
    _ = detached.write_text(row.replace("Selected native reply", "A different reply") + "\n")
    _ = detached.replace(record)
    (replacement,) = projection.read()
    assert isinstance(replacement, BridgeProjection)
    assert replacement.provider_item_id == item.provider_item_id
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
    payloads = AntigravityRecord(record, session_id=_BINDING.native_session_id).read()
    items = [p.item for p in payloads if isinstance(p, BridgeProjection)]

    calls = [item for item in items if item.kind == "tool_call"]
    assert all(item.reply_mode is None for item in calls)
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
    payloads = AntigravityRecord(record, session_id=_BINDING.native_session_id).read()
    notes = [
        p.item for p in payloads if isinstance(p, BridgeProjection) and p.item.kind == "system_note"
    ]
    assert all(item.reply_mode is None for item in notes)
    assert [(n.note_type, n.note_harness, n.source) for n in notes] == [
        ("subagent_message", "antigravity", f"subagent:{child_id}"),
        ("background_task", "antigravity", "background_task"),
        ("scheduled_wake", "antigravity", "scheduled_wake"),
        ("compact_summary", "antigravity", None),
    ]
    assert notes[0].payload == "status:Subagent finished task"


def _summary_and_tail_response(
    request: httpx.Request,
    *,
    status: str,
    fail_tail: bool,
    calls: list[str],
) -> httpx.Response:
    method = request.url.path.rsplit("/", 1)[-1]
    calls.append(method)
    if method == "GetAllCascadeTrajectories":
        return httpx.Response(
            200,
            json={"trajectorySummaries": {"cascade-example": {"status": status, "stepCount": 1}}},
        )
    if method == "GetCascadeTrajectorySteps":
        if fail_tail:
            # Simulate an oversized tail response beyond the response limit.
            return httpx.Response(200, content=b"x" * (32 * 1024 * 1024 + 1))
        step = {
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "status": "CORTEX_STEP_STATUS_DONE",
            "userInput": {"clientMessageId": "msg-1"},
        }
        return httpx.Response(200, json={"steps": [step]})
    raise AssertionError(f"Unexpected RPC method {method}")


async def test_session_observe_tracks_active_subagents_and_degrades_gracefully() -> None:
    server = AntigravityServer("127.0.0.1:4101", "fixture-csrf")
    trajectory_status = "CASCADE_RUN_STATUS_IDLE"
    fail_tail_steps = False
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        return _summary_and_tail_response(
            request, status=trajectory_status, fail_tail=fail_tail_steps, calls=calls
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

        # Idle main trajectory with idle/active/descendant subagents keeps parent status idle.
        for case, expected_ids, expected_desc in (
            ((AgySubagentInfo(external_id="c1", running=False),), [], []),
            ((AgySubagentInfo(external_id="c1", running=True, working=True),), ["c1"], [0]),
            (
                (
                    AgySubagentInfo(
                        external_id="c1",
                        running=False,
                        active_workers_count=2,
                        active_descendants_count=2,
                    ),
                ),
                ["c1"],
                [2],
            ),
        ):
            subagents = case
            assert await session.observe() == ("idle", frozenset({"msg-1"}))
            assert [s.external_id for s in session.last_subagents] == expected_ids
            assert [s.active_descendants_count for s in session.last_subagents] == expected_desc
        assert list_calls == 3

        # Subagent query error degrades cleanly to idle while keeping server handle
        fail_list = True
        assert await session.observe() == ("idle", frozenset({"msg-1"}))
        assert session.server is server
        assert list_calls == 4

        # Live main trajectory skips subagent query completely
        fail_list = False
        trajectory_status = "CASCADE_RUN_STATUS_RUNNING"
        assert await session.observe() == ("running", frozenset({"msg-1"}))
        assert list_calls == 4

        # Never calls full GetCascadeTrajectory
        assert "GetCascadeTrajectory" not in calls


async def test_session_observe_degrades_only_client_ids_on_oversized_tail() -> None:
    server = AntigravityServer("127.0.0.1:4103", "fixture-csrf")
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        return _summary_and_tail_response(
            request, status="CASCADE_RUN_STATUS_IDLE", fail_tail=True, calls=calls
        )

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("idle", frozenset())
        assert session.server is server
    assert calls == ["GetAllCascadeTrajectories", "GetCascadeTrajectorySteps"]


async def test_session_observe_reads_subagents_from_summaries_without_full_trajectory() -> None:
    server = AntigravityServer("127.0.0.1:4102", "fixture-csrf")
    calls: list[str] = []
    child_status = "CASCADE_RUN_STATUS_RUNNING"

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        assert method == "GetAllCascadeTrajectories"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "cascade-example": {"status": "CASCADE_RUN_STATUS_IDLE"},
                    "child-1": {
                        "status": child_status,
                        "killed": False,
                        "trajectoryMetadata": {"parentConversationId": "cascade-example"},
                    },
                }
            },
        )

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("idle", frozenset())
        assert [(s.external_id, s.working) for s in session.last_subagents] == [("child-1", True)]
        child_status = "CASCADE_RUN_STATUS_IDLE"
        assert await session.observe() == ("idle", frozenset())
        assert session.last_subagents == ()
    assert calls == ["GetAllCascadeTrajectories", "GetAllCascadeTrajectories"]


def test_antigravity_record_reads_a_multi_block_record_to_its_end(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    row_tpl = (
        '{{"type":"PLANNER_RESPONSE","status":"DONE","content":"msg-{idx:05d} {pad}",'
        '"tool_calls":[],"created_at":"2026-12-20T08:00:00Z"}}\n'
    )
    pad = "a" * 4000
    _ = record.write_text("".join(row_tpl.format(idx=i, pad=pad) for i in range(180)))
    assert record.stat().st_size > 600_000

    reader = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    payloads = reader.read()
    assert not reader.at_end
    while not reader.at_end:
        payloads += reader.read()
    assert reader.offset == record.stat().st_size
    assert len([p for p in payloads if isinstance(p, BridgeProjection)]) == 180


def _write_media_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    import os
    from io import BytesIO

    from PIL import Image

    brain = tmp_path / "00000000-0000-4000-a000-00000000f027"
    uploads = brain / ".user_uploaded"
    logs = brain / ".system_generated" / "logs"
    uploads.mkdir(parents=True)
    logs.mkdir(parents=True)

    small_png = uploads / "uploaded_small.png"
    buf = BytesIO()
    Image.new("RGB", (64, 32), (10, 120, 200)).save(buf, format="PNG")
    _ = small_png.write_bytes(buf.getvalue())

    large_png = uploads / "uploaded_large.png"
    noise = Image.frombytes("RGB", (640, 480), os.urandom(640 * 480 * 3))
    large_buf = BytesIO()
    noise.save(large_buf, format="PNG")
    assert len(large_buf.getvalue()) > 200 * 1024
    _ = large_png.write_bytes(large_buf.getvalue())

    outside = tmp_path / "outside.png"
    _ = outside.write_bytes(buf.getvalue())
    return logs / "transcript_full.jsonl", small_png, large_png, uploads / "missing.jpg", outside


def test_antigravity_user_input_projects_media_and_degrades_when_missing(tmp_path: Path) -> None:
    record, small_png, large_png, missing, outside = _write_media_fixture(tmp_path)
    rows: list[dict[str, object]] = [
        {
            "step_index": 1,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-21T08:30:51Z",
            "content": "<USER_REQUEST>\nCheck screenshot\n</USER_REQUEST>",
            "media": [
                {"mime_type": "image/png", "uri": str(small_png)},
                {"mime_type": "image/jpeg", "uri": str(missing)},
                {"mime_type": "image/png", "uri": str(outside)},
            ],
        },
        {
            "step_index": 2,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-21T08:31:00Z",
            "content": "<USER_REQUEST>\nLarge screenshot\n</USER_REQUEST>",
            "media": [{"mime_type": "image/png", "uri": str(large_png)}],
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T08:31:01Z",
            "content": "Reviewed both images.",
            "tool_calls": [],
        },
    ]
    _ = record.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    payloads = AntigravityRecord(record, session_id=_BINDING.native_session_id).read()
    first, second = (
        p.item
        for p in payloads
        if isinstance(p, BridgeProjection) and p.item.kind == "user_message"
    )
    assert first.payload == "Check screenshot"
    assert first.images is not None and first.images[0].startswith("data:image/png;base64,")
    assert len(first.images) == 1
    assert first.image_dimensions is not None and first.image_dimensions[0] is not None
    assert (first.image_dimensions[0].width, first.image_dimensions[0].height) == (64, 32)
    assert second.payload == "Large screenshot"
    assert second.images is not None and second.images[0].startswith("data:image/webp;base64,")
    assert len(second.images) == 1 and len(second.images[0]) <= 220 * 1024
    assert second.image_dimensions is not None and second.image_dimensions[0] is not None


def _background_record_rows() -> list[dict[str, object]]:
    return [
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-19T00:00:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "python3 -m http.server 8766",
                        "toolSummary": "Live daemon",
                        "IsDaemon": True,
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "sleep 99",
                        "toolSummary": "Canceled daemon",
                        "IsDaemon": True,
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "gh pr checks --watch",
                        "toolSummary": "Old bg command",
                    },
                },
                {
                    "name": "schedule",
                    "args": {"CronExpression": "*/15 * * * *", "Prompt": "killed cron"},
                },
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-19T00:00:01Z",
            "content": "Tool is running as a background task with task id: cascade-example/task-2\n",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-19T00:00:02Z",
            "content": "Tool is running as a background task with task id: cascade-example/task-3\n",
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-19T00:00:03Z",
            "content": "Tool is running as a background task with task id: cascade-example/task-4\n",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-19T00:00:04Z",
            "content": "Tool is running as a background task with task id: cascade-example/task-5\n",
        },
        {
            "step_index": 6,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-19T00:10:00Z",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-19T00:10:00Z sender=cascade-example/task-3 "
                "priority=MESSAGE_PRIORITY_LOW "
                'content=Task id "cascade-example/task-3" was canceled with result:\n'
                "Tool execution was canceled\n"
                "</SYSTEM_MESSAGE>"
            ),
        },
        {
            "step_index": 7,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-19T00:11:00Z",
            "tool_calls": [
                {
                    "name": "manage_task",
                    "args": {"Action": "kill", "TaskId": "cascade-example/task-5"},
                }
            ],
        },
        {
            "step_index": 8,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-19T00:11:01Z",
            "content": 'Task "cascade-example/task-5" cancelled.',
        },
        {
            "step_index": 9,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T08:50:00Z",
            "tool_calls": [
                {
                    "name": "schedule",
                    "args": {"CronExpression": "*/5 * * * *", "Prompt": "active cron"},
                }
            ],
        },
        {
            "step_index": 10,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-21T08:50:01Z",
            "content": "Tool is running as a background task with task id: cascade-example/task-10\n",
        },
    ]


def test_antigravity_record_recovers_background_items_during_warmup_and_live(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    record = tmp_path / "record.jsonl"
    _ = record.write_text("\n".join(json.dumps(r) for r in _background_record_rows()) + "\n")
    now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC).timestamp()

    active_sub = AgySubagentInfo(
        external_id="sub-1",
        running=True,
        label="Worker",
        started_at="2026-12-21T08:55:00Z",
        active_workers_count=2,
    )
    idle_sub = AgySubagentInfo(external_id="sub-2", running=False, label="Done")

    restarted = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    _ = restarted.read()
    items = restarted.background_items(now=now, active_subagents=(active_sub, idle_sub))
    assert [(item.kind, item.item_id, item.active_workers_count) for item in items] == [
        ("schedule", "cascade-example/task-10", 0),
        ("agent", "sub-1", 2),
        ("command", "cascade-example/task-2", 0),
    ]
    assert items[0].has_live_schedule is True and items[0].working is False
    assert items[1].active_descendants_count == 2
    assert items[2].has_live_background is True and items[2].working is False
    # Live daemon keeps until=None even after >24h; started_at matches its launch row.
    assert items[2].until is None
    assert items[2].started_at == datetime(2026, 12, 19, 0, 0, 1, tzinfo=UTC).timestamp()
    assert items[1].description == "Worker (sub-1)"
    assert items[1].started_at == datetime(2026, 12, 21, 8, 55, tzinfo=UTC).timestamp()
    assert items[2].description.startswith("[daemon] Live daemon:")


async def test_session_observe_extracts_subagents_even_when_main_running() -> None:
    server = AntigravityServer("127.0.0.1:4105", "fixture-csrf")
    calls: list[str] = []
    main_status = "CASCADE_RUN_STATUS_RUNNING"

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        assert method == "GetAllCascadeTrajectories"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "cascade-example": {"status": main_status},
                    "child-live": {
                        "status": "CASCADE_RUN_STATUS_RUNNING",
                        "killed": False,
                        "createdTime": "2026-12-21T09:00:00Z",
                        "trajectoryMetadata": {
                            "parentConversationId": "cascade-example",
                            "subagentSpec": {"role": "Active Worker"},
                        },
                    },
                    "child-idle": {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "killed": False,
                        "trajectoryMetadata": {
                            "parentConversationId": "cascade-example",
                            "subagentSpec": {"role": "Finished Worker"},
                        },
                    },
                }
            },
        )

    async def connect() -> AntigravityServer:
        return server

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        session = AntigravitySession("cascade-example", http, connect, server=server)
        assert await session.observe() == ("running", frozenset())
        assert [(s.external_id, s.label, s.running) for s in session.last_subagents] == [
            ("child-live", "Active Worker", True)
        ]
        # Unavailable clears last_subagents cleanly.
        main_status = "CASCADE_RUN_STATUS_UNKNOWN_BROKEN"
        with pytest.raises(RuntimeError):
            _ = await session.observe()
    assert calls == ["GetAllCascadeTrajectories", "GetAllCascadeTrajectories"]


async def test_attached_sender_publishes_background_deltas_and_clears_on_unavailable(
    tmp_path: Path,
) -> None:
    host = _Host()
    subs: tuple[AgySubagentInfo, ...] = (
        AgySubagentInfo(external_id="sub-1", running=True, label="Researcher"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            sender.active_subagents = lambda: subs
            sender.clock = lambda: 1_797_843_600.0
            await sender.publish_projection("running")
            await sender.publish_projection("running")
            subs = ()
            await sender.publish_projection("running")
            subs = (AgySubagentInfo(external_id="sub-2", running=True, label="Builder"),)
            await sender.publish_projection("running")
            await sender.publish_projection("unavailable")

    statuses = [
        event for batch in host.events for event in batch.events if isinstance(event, BridgeStatus)
    ]
    assert [
        (s.status, s.working, [item.item_id for item in (s.background_items or ())])
        for s in statuses
    ] == [
        ("running", True, ["sub-1"]),
        ("running", True, []),
        ("running", True, ["sub-2"]),
        ("unavailable", None, []),
    ]


def test_antigravity_record_projects_authoritative_work_item_timing(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    rows: list[dict[str, object]] = [
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-21T18:00:05Z",
            "content": "<USER_REQUEST>Check timing</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-21T18:00:06Z",
            "thinking": "Analyzing logs",
            "thinkingDuration": "4.5s",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "echo hi"}},
                {"name": "read_file", "args": {"Path": "fixture-a"}},
                {"name": "bad_clock", "args": {"Path": "fixture-b"}},
            ],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-21T18:00:25Z",
            "content": "Created At: 2026-12-22T02:00:25+08:00\nCompleted At: 2026-12-22T02:00:35+08:00\nhi",
        },
        {
            "type": "GENERIC",
            "status": "RUNNING",
            "step_index": 3,
            "created_at": "2026-12-21T18:00:36Z",
            "content": "Running in background",
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 4,
            "created_at": "2026-12-21T18:00:40Z",
            "content": "Created At: 2026-12-22T02:00:40+08:00\nCompleted At: 2026-12-22T02:00:30+08:00\nskewed",
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 5,
            "created_at": "2026-12-21T18:00:50Z",
            "thinking": "No duration field",
            "content": "All done.",
            "tool_calls": [],
        },
    ]
    _ = record.write_text("".join(json.dumps(row) + "\n" for row in rows))
    reader = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    payloads = reader.read()
    items = [p.item for p in payloads if isinstance(p, BridgeProjection)]
    summary = [(item.kind, item.started_at, item.ended_at) for item in items]
    assert summary == [
        ("user_message", None, None),
        ("reasoning", "2026-12-21T18:00:06+00:00", "2026-12-21T18:00:10.500000+00:00"),
        ("tool_call", "2026-12-21T18:00:06+00:00", None),
        ("tool_call", "2026-12-21T18:00:06+00:00", None),
        ("tool_call", "2026-12-21T18:00:06+00:00", None),
        ("tool_call_output", "2026-12-21T18:00:25+00:00", "2026-12-21T18:00:35+00:00"),
        ("tool_call_output", "2026-12-21T18:00:36+00:00", None),
        ("tool_call_output", "2026-12-21T18:00:40+00:00", None),
        ("reasoning", "2026-12-21T18:00:50+00:00", None),
        ("assistant_message", None, None),
    ]
