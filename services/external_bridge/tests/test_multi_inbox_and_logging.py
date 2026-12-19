from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.external_bridge.core import (
    BridgeState,
    BridgeStateStore,
    ExternalBridgeConfig,
    ExternalBridgeService,
    McpStreamableClient,
)
from services.external_bridge.providers.antigravity import (
    AntigravityRuntimeAdapter,
    FakeAgyConversationPort,
)

_TEST_TOKEN = "svc-" + hashlib.sha256(b"multi-inbox-test-token").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


class _QueueSseStream(httpx.AsyncByteStream):
    def __init__(self, queue: asyncio.Queue[bytes | None]) -> None:
        self._queue = queue

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return
            yield chunk


def _append_jsonl(path: Path, row: dict[str, object]) -> None:
    line = json.dumps(row) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(line)


@dataclass(slots=True)
class _FakeMcpBackend:
    sse_queue: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue)
    inbox_items: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    acked_ids: list[int] = field(default_factory=list[int])
    inbox_reads: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    reported_batches: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    reported_runtime_states: list[dict[str, object]] = field(
        default_factory=list[dict[str, object]]
    )
    displayed_replies: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def _unread_inbox(self, args: dict[str, object]) -> list[dict[str, object]]:
        assert args["unread_only"] is True
        after_id, limit = args["after_id"], args["limit"]
        assert isinstance(after_id, int) and isinstance(limit, int)
        self.inbox_reads.append((after_id, limit))
        rows: dict[int, dict[str, object]] = {}
        for item in self.inbox_items:
            inbox_id = item["id"]
            assert isinstance(inbox_id, int)
            if inbox_id > after_id and inbox_id not in self.acked_ids:
                rows[inbox_id] = item
        return [rows[inbox_id] for inbox_id in sorted(rows)[:limit]]

    def _tool_result(self, tool: str, args: dict[str, object]) -> dict[str, object]:
        if tool == "get_status":
            return {"alias": 12, "uuid": "agent-uuid-12"}
        if tool == "get_inbox":
            return {"messages": self._unread_inbox(args)}
        if tool == "ack_inbox":
            raw_ids = args.get("inbox_ids")
            if is_object_list(raw_ids):
                self.acked_ids.extend(
                    x for x in raw_ids if isinstance(x, int) and not isinstance(x, bool)
                )
            return {"acked": len(self.acked_ids)}
        if tool == "report_work_steps":
            self.reported_batches.append(args)
            return {"ok": True}
        if tool == "report_runtime_state":
            self.reported_runtime_states.append(args)
            return {"ok": True}
        if tool == "display_to_user":
            self.displayed_replies.append(args)
            return {"ok": True}
        raise AssertionError(f"unexpected MCP tool call {tool}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                stream=_QueueSseStream(self.sse_queue),
                headers={"content-type": "text/event-stream"},
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        method = str(body.get("method"))
        rpc_id = body["id"]
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "sess-live"},
            )
        params = body.get("params")
        assert is_object_dict(params)
        raw_args = params.get("arguments")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        structured = self._tool_result(str(params["name"]), args)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": structured,
                    "isError": False,
                },
            },
        )


def _make_service(
    *,
    transcript_path: Path,
    state_store: BridgeStateStore,
    port: FakeAgyConversationPort,
    http_client: httpx.AsyncClient,
    session_id: str = "conv-multi",
) -> ExternalBridgeService:
    uuid_seq = iter([f"id-{n}" for n in range(1, 50)])
    mcp = McpStreamableClient(
        mcp_url="https://meiva.example/mcp",
        token_provider=lambda: _TEST_TOKEN,
        http_client=http_client,
    )
    adapter = AntigravityRuntimeAdapter(port=port, make_uuid=lambda: next(uuid_seq))
    return ExternalBridgeService(
        config=ExternalBridgeConfig(
            mcp_url="https://meiva.example/mcp",
            agent_alias=12,
            agent_uuid=None,
            label=None,
            session_id=session_id,
            transcript_path=transcript_path,
            poll_interval_s=0.02,
            ack_timing="after",
        ),
        mcp=mcp,
        adapter=adapter,
        state_store=state_store,
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: next(uuid_seq),
    )


def _append_turn_rows(path: Path, rows: list[dict[str, object]]) -> None:
    for row in rows:
        _append_jsonl(path, row)


@pytest.mark.parametrize(
    ("inbox_id", "already_acked"),
    [
        pytest.param(41, False, id="below-cursor"),
        pytest.param(42, False, id="at-cursor"),
        pytest.param(44, False, id="above-cursor"),
        pytest.param(41, True, id="acked-below-cursor"),
    ],
)
async def test_named_wake_delivers_only_the_named_unread_item(
    tmp_path: Path, inbox_id: int, already_acked: bool
) -> None:
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    state_store.save(BridgeState(last_acked_inbox_id=42))
    composed = "<system_note>\nNotice from MMH:\n\nComposed task\n</system_note>"
    initial_acks = [inbox_id] if already_acked else []
    backend = _FakeMcpBackend(
        inbox_items=[
            {"id": 40, "content": "An earlier unread item"},
            {"id": inbox_id, "content": composed},
            {"id": 43, "content": "A different unread item"},
            {"id": 45, "content": "Another unread item"},
        ],
        acked_ids=list(initial_acks),
    )
    port = FakeAgyConversationPort()

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_service(
            transcript_path=tmp_path / "transcript.jsonl",
            state_store=state_store,
            port=port,
            http_client=http,
        )
        _ = await service.bootstrap()
        await service._handle_sse_event(
            1,
            {
                "event_type": "inbox_message",
                "payload": {"inbox_id": inbox_id, "content": "Raw event text"},
            },
        )

    assert backend.inbox_reads == [(inbox_id - 1, 1)]
    if already_acked:
        assert backend.acked_ids == initial_acks
        assert port.sent_messages == []
        assert state_store.load().last_acked_inbox_id == 42
    else:
        assert backend.acked_ids == [inbox_id]
        assert [(sent.client_message_id, sent.text) for sent in port.sent_messages] == [
            (f"meiva-inbox-{inbox_id}-id-1", composed)
        ]
        assert state_store.load().last_acked_inbox_id == max(42, inbox_id)


@pytest.mark.parametrize("at_startup", [True, False], ids=["startup", "unnamed-wake"])
async def test_inbox_sweep_keeps_the_persisted_ack_cursor(tmp_path: Path, at_startup: bool) -> None:
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    state_store.save(BridgeState(last_acked_inbox_id=42))
    backend = _FakeMcpBackend(
        inbox_items=[{"id": 41, "content": "Older unread"}, {"id": 43, "content": "New unread"}]
    )
    port = FakeAgyConversationPort()
    stop = asyncio.Event()
    stop.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_service(
            transcript_path=tmp_path / "transcript.jsonl",
            state_store=state_store,
            port=port,
            http_client=http,
        )
        if at_startup:
            await service.run(stop)
        else:
            _ = await service.bootstrap()
            await service._handle_sse_event(1, {"event_type": "inbox_message"})

    assert backend.inbox_reads == [(42, 50)]
    assert backend.acked_ids == [43]
    assert [sent.text for sent in port.sent_messages] == ["New unread"]


async def test_two_inbox_messages_arriving_closely_while_turn_running_attribute_accurately(
    tmp_path: Path,
) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_service(
            transcript_path=transcript_path,
            state_store=state_store,
            port=port,
            http_client=http,
        )
        _ = await service.bootstrap()

        backend.inbox_items.append({"id": 101, "from_principal": "user", "content": "First task"})
        assert await service.drain_inbox_once() == 1
        _append_turn_rows(
            transcript_path,
            [
                {
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-15T10:00:01Z",
                    "content": "First task",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "step_index": 1,
                    "created_at": "2026-12-15T10:00:02Z",
                    "thinking": "Working on first task",
                    "meiva_reasoning_ms": 200,
                    "tool_calls": [
                        {
                            "name": "mcp_meiva-cluster_display_to_user",
                            "args": {"content": "Early 1"},
                        }
                    ],
                },
            ],
        )
        assert await service.project_once() == (1, 0)
        mid_state = state_store.load()
        assert (
            mid_state.active_inbox_id,
            mid_state.turn_used_display_tool,
            mid_state.active_turn_started,
        ) == (101, True, True)

        backend.inbox_items.append({"id": 102, "from_principal": "user", "content": "Second task"})
        assert await service.drain_inbox_once() == 1
        after_second_wake = state_store.load()
        assert (after_second_wake.active_inbox_id, after_second_wake.turn_used_display_tool) == (
            101,
            True,
        )
        assert dict(after_second_wake.pending_inbox_prompts) == {102: "Second task"}

        _append_turn_rows(
            transcript_path,
            [
                {
                    "type": "GENERIC",
                    "status": "DONE",
                    "step_index": 2,
                    "created_at": "2026-12-15T10:00:03Z",
                    "content": "displayed",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "step_index": 3,
                    "created_at": "2026-12-15T10:00:04Z",
                    "content": "Closing summary 1",
                },
            ],
        )
        assert await service.project_once() == (1, 0)
        assert backend.displayed_replies == []
        assert backend.reported_batches[-1]["inbox_id"] == 101

        _append_turn_rows(
            transcript_path,
            [
                {
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-15T10:00:05Z",
                    "content": "Second task",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "step_index": 4,
                    "created_at": "2026-12-15T10:00:06Z",
                    "thinking": "Working on second task",
                    "meiva_reasoning_ms": 200,
                    "content": "Answer 2",
                },
            ],
        )
        assert await service.project_once() == (1, 1)
        assert [(b["inbox_id"], b["turn_key"]) for b in backend.reported_batches] == [
            (101, "inbox:101"),
            (101, "inbox:101"),
            (102, "inbox:102"),
        ]
        assert [(r["inbox_id"], r["content"]) for r in backend.displayed_replies] == [
            (102, "Answer 2")
        ]
        assert state_store.load().pending_inbox_prompts == ()


async def test_two_identical_pending_prompts_and_human_followup_attribution(
    tmp_path: Path,
) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_service(
            transcript_path=transcript_path,
            state_store=state_store,
            port=port,
            http_client=http,
        )
        _ = await service.bootstrap()

        backend.inbox_items.extend(
            [
                {"id": 201, "from_principal": "user", "content": "ping"},
                {"id": 202, "from_principal": "user", "content": "ping"},
            ]
        )
        assert await service.drain_inbox_once() == 2

        for idx, reply in enumerate(("pong 1", "pong 2"), start=1):
            _append_jsonl(
                transcript_path,
                {
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": f"2026-12-15T10:00:0{idx}Z",
                    "content": "ping",
                },
            )
            _append_jsonl(
                transcript_path,
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "step_index": idx,
                    "created_at": f"2026-12-15T10:00:1{idx}Z",
                    "content": reply,
                },
            )
        assert await service.project_once() == (0, 2)
        assert [(r["inbox_id"], r["content"]) for r in backend.displayed_replies] == [
            (201, "pong 1"),
            (202, "pong 2"),
        ]

        _append_jsonl(
            transcript_path,
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-15T10:01:00Z",
                "content": "Local human follow-up",
            },
        )
        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 3,
                "created_at": "2026-12-15T10:01:01Z",
                "thinking": "Handling local turn",
                "meiva_reasoning_ms": 100,
                "content": "Local reply",
            },
        )
        assert await service.project_once() == (1, 1)
        assert "inbox_id" not in backend.reported_batches[-1]
        assert backend.reported_batches[-1]["turn_key"] == "conv:conv-multi:turn:1"
        assert "inbox_id" not in backend.displayed_replies[-1]
        assert backend.displayed_replies[-1]["content"] == "Local reply"


class _SlowReportTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        backend: _FakeMcpBackend,
        report_started: asyncio.Event,
        allow_report_finish: asyncio.Event,
    ) -> None:
        self._backend = backend
        self._report_started = report_started
        self._allow_report_finish = allow_report_finish

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
            params = body.get("params")
            if is_object_dict(params) and params.get("name") == "report_work_steps":
                self._report_started.set()
                _ = await self._allow_report_finish.wait()
        return self._backend.handle(request)


async def test_project_once_preserves_concurrent_wake_state_updates(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    port = FakeAgyConversationPort()
    report_started = asyncio.Event()
    allow_report_finish = asyncio.Event()
    backend = _FakeMcpBackend()
    transport = _SlowReportTransport(backend, report_started, allow_report_finish)

    async with httpx.AsyncClient(transport=transport) as http:
        service = _make_service(
            transcript_path=transcript_path,
            state_store=state_store,
            port=port,
            http_client=http,
            session_id="conv-race",
        )
        _ = await service.bootstrap()

        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-15T10:00:01Z",
                "thinking": "Local work",
                "meiva_reasoning_ms": 100,
            },
        )
        proj_task = asyncio.create_task(service.project_once())
        _ = await report_started.wait()

        note = "<system_note>\nNotice from MMH:\n\nWake 302\n</system_note>"
        backend.inbox_items.append({"id": 302, "from_principal": "system", "content": note})
        await service._handle_sse_event(
            9,
            {
                "event_type": "inbox_message",
                "payload": {"inbox_id": 302, "from_principal": "system", "content": "Wake 302"},
            },
        )
        allow_report_finish.set()
        assert await proj_task == (1, 0)

        saved = state_store.load()
        assert saved.last_sse_event_id == 9
        assert saved.last_acked_inbox_id == 302
        assert 302 in saved.processed_inbox_ids
        assert dict(saved.pending_inbox_prompts) == {302: note}


async def test_service_lifecycle_logging_milestones(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "GET":
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text="temporarily unavailable")
            return backend.handle(request)
        return backend.handle(request)

    caplog.set_level(logging.INFO, logger="services.external_bridge.core.service")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service = _make_service(
            transcript_path=transcript_path,
            state_store=state_store,
            port=port,
            http_client=http,
        )
        stop_event = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            _ = group.create_task(service.run(stop_event=stop_event))
            try:
                while attempts < 2:
                    await asyncio.sleep(0.01)
                backend.inbox_items.append(
                    {"id": 101, "from_principal": "user", "content": "Check logs"}
                )
                sse_payload = json.dumps(
                    {
                        "event_type": "inbox_message",
                        "payload": {
                            "inbox_id": 101,
                            "from_principal": "user",
                            "content": "Check logs",
                        },
                    }
                )
                await backend.sse_queue.put(
                    f"id: 1\nevent: inbox_message\ndata: {sse_payload}\n\n".encode()
                )
                while 101 not in backend.acked_ids:
                    await asyncio.sleep(0.01)
            finally:
                stop_event.set()
                await backend.sse_queue.put(None)

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "bound #12 (agent-uuid-12)" in messages
    assert "agent_uuid=agent-uuid-12" in messages
    assert "mcp_session_id=sess-live" in messages
    assert "Wake delivered inbox_id=101" in messages
    assert "reconnecting" in messages
