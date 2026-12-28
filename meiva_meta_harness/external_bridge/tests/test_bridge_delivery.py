import asyncio
import json
from collections.abc import Generator, Mapping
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
    MAX_BRIDGE_BODY_BYTES,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgePayload,
    BridgeProjection,
    BridgePull,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus, TimelineItem
from base.lm.harness.antigravity.rpc import AgySubagentInfo, AntigravityServer
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.tests.antigravity_fixture import (
    input_row,
    input_step,
    read_record,
    write_rows,
)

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
        write_rows(root / "record.jsonl", input_row(0, text))

    async def observe() -> tuple[AttachedRunStatus, Mapping[int, str]]:
        # The app's steps name the message that it was sent.
        calls = root / "calls"
        sent = calls.read_text().splitlines() if calls.exists() else []
        return "idle", dict(enumerate(sent))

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
            await restarted.sync()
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


async def test_events_go_out_in_requests_the_host_takes(tmp_path: Path) -> None:
    host = _Host()
    # Few enough events for one batch, and together over the size of one request.
    texts = ["\x01" * 128 * 1024 for _ in range(50)]
    payloads: list[BridgePayload] = [
        BridgeProjection(
            provider_turn_id="turn",
            provider_item_id=f"item-{index}",
            follows=None,
            item=TimelineItem(item_id=f"item-{index}", kind="reasoning", payload=text),
        )
        for index, text in enumerate(texts)
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if len(request.content) > MAX_BRIDGE_BODY_BYTES:
            return httpx.Response(413)
        return host.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with _sender(tmp_path, http) as sender:
            await sender.bridge.deliver(unsent := list(payloads))
    assert unsent == []
    assert [event for batch in host.events for event in batch.events] == payloads


@pytest.mark.parametrize("path", [BRIDGE_HINTS, BRIDGE_PULL, BRIDGE_EVENTS])
async def test_a_host_that_fails_a_request_does_not_end_the_session(
    tmp_path: Path, path: str
) -> None:
    host = _Host()
    failures = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal failures
        if request.url.path == path and failures < 2:
            failures += 1
            return httpx.Response(500)
        return host.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with _sender(tmp_path, http) as sender:
            run = asyncio.create_task(sender.run())
            async with asyncio.timeout(10):
                while (failures < 2 or not host.requests) and not run.done():
                    await asyncio.sleep(0.01)
            assert not run.done()
            _ = run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run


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
    assert read_record(projection) == []
    with record.open("a") as stream:
        _ = stream.write("\n")
    (item,) = read_record(projection)
    assert isinstance(item, BridgeProjection)
    assert item.item.kind == "assistant_message"
    assert item.item.payload == "Selected native reply"
    assert item.item.reply_mode == "bridge"
    detached = tmp_path / "detached.jsonl"
    _ = detached.write_text(row.replace("Selected native reply", "A different reply") + "\n")
    _ = detached.replace(record)
    (replacement,) = read_record(projection)
    assert isinstance(replacement, BridgeProjection)
    assert replacement.provider_item_id == item.provider_item_id
    assert replacement.item.payload == "A different reply"
    assert (item.follows, replacement.follows) == (None, None)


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
    payloads = read_record(AntigravityRecord(record, session_id=_BINDING.native_session_id))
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


def test_each_native_item_names_the_one_before_it(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    rows = _subagent_record_rows("00000000-0000-4000-8000-00000000f013")
    _ = record.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    payloads = read_record(AntigravityRecord(record, session_id=_BINDING.native_session_id))
    items = [payload for payload in payloads if isinstance(payload, BridgeProjection)]
    assert len(items) > 2
    assert [item.follows for item in items] == [None, *(item.ref for item in items[:-1])]


def test_native_projection_tags_typed_system_notes(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    child_id = "00000000-0000-4000-8000-00000000f013"
    _ = record.write_text(
        "\n".join(json.dumps(row) for row in _subagent_record_rows(child_id)) + "\n"
    )
    payloads = read_record(AntigravityRecord(record, session_id=_BINDING.native_session_id))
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
            return httpx.Response(200, content=b"not json")
        return httpx.Response(200, json={"steps": [input_step("msg-1")]})
    raise AssertionError(f"Unexpected RPC method {method}")


async def test_session_observe_degrades_only_client_ids_on_unreadable_steps() -> None:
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
        assert await session.observe() == ("idle", None)
        assert session.server is server
    assert calls == ["GetAllCascadeTrajectories", "GetCascadeTrajectorySteps"]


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
    payloads = read_record(reader)
    assert not reader.at_end
    while not reader.at_end:
        payloads += read_record(reader)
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
        input_row(
            1,
            "Check screenshot",
            created_at="2026-12-21T08:30:51Z",
            media=[
                {"mime_type": "image/png", "uri": str(small_png)},
                {"mime_type": "image/jpeg", "uri": str(missing)},
                {"mime_type": "image/png", "uri": str(outside)},
            ],
        ),
        input_row(
            2,
            "Large screenshot",
            created_at="2026-12-21T08:31:00Z",
            media=[{"mime_type": "image/png", "uri": str(large_png)}],
        ),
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
    payloads = read_record(AntigravityRecord(record, session_id=_BINDING.native_session_id))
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
        parent_id="sub-0",
    )

    restarted = AntigravityRecord(record, session_id=_BINDING.native_session_id)
    _ = read_record(restarted)
    items = restarted.background_items(now=now, active_subagents=(active_sub,))
    assert [(item.kind, item.item_id, item.parent_id) for item in items] == [
        ("schedule", "cascade-example/task-10", None),
        ("agent", "sub-1", "sub-0"),
        ("command", "cascade-example/task-2", None),
    ]
    # Live daemon keeps until=None even after >24h; started_at matches its launch row.
    assert items[2].until is None
    assert items[2].started_at == datetime(2026, 12, 19, 0, 0, 1, tzinfo=UTC).timestamp()
    assert items[1].description == "Worker"
    assert items[1].started_at == datetime(2026, 12, 21, 8, 55, tzinfo=UTC).timestamp()
    assert items[2].description.startswith("[daemon] Live daemon:")


async def test_session_observe_extracts_subagents_even_when_main_running() -> None:
    server = AntigravityServer("127.0.0.1:4105", "fixture-csrf")
    calls: list[str] = []
    main_status = "CASCADE_RUN_STATUS_RUNNING"

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "GetCascadeTrajectorySteps":
            return httpx.Response(200, json={})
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
        assert await session.observe() == ("running", {})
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
        input_row(0, "Check timing", created_at="2026-12-21T18:00:05Z"),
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
    payloads = read_record(reader)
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


def test_antigravity_user_input_projects_non_image_media_without_duplicating_names(
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    rows: list[dict[str, object]] = [
        input_row(
            1,
            "",
            created_at="2026-12-21T08:30:51Z",
            media=[
                {"mime_type": "audio/wav", "uri": "/ws/voice.wav"},
                {"mime_type": "video/mp4", "uri": "/ws/clip.mp4"},
                {"mime_type": "application/pdf", "uri": ""},
            ],
        ),
        input_row(
            2,
            "Review uploads/id/report.pdf",
            created_at="2026-12-21T08:31:00Z",
            media=[{"mime_type": "application/pdf", "uri": "/ws/uploads/id/report.pdf"}],
        ),
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-21T08:31:01Z",
            "content": "Done.",
            "tool_calls": [],
        },
    ]
    _ = record.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    payloads = read_record(AntigravityRecord(record, session_id=_BINDING.native_session_id))
    first, second = (
        p.item
        for p in payloads
        if isinstance(p, BridgeProjection) and p.item.kind == "user_message"
    )
    assert first.images is None and first.image_dimensions is None
    assert first.payload == (
        "[Attached media: voice.wav (audio/wav)]\n"
        "[Attached media: clip.mp4 (video/mp4)]\n"
        "[Attached media: application/pdf]"
    )
    assert second.payload == "Review uploads/id/report.pdf"
    assert second.images is None
