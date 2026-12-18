from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.external_bridge.core import (
    BridgeState,
    BridgeStateStore,
    ExternalBridgeConfig,
    ExternalBridgeService,
    McpStreamableClient,
    TranscriptProjector,
    read_eof_cursor,
)
from services.external_bridge.providers.antigravity import (
    AntigravityRuntimeAdapter,
    FakeAgyConversationPort,
)

_TEST_TOKEN = "svc-" + hashlib.sha256(b"service-test-token").hexdigest()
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


def _reply_contents(backend: _FakeMcpBackend) -> list[object]:
    return [r["content"] for r in backend.displayed_replies]


def _append_jsonl(path: Path, row: dict[str, object]) -> None:
    line = json.dumps(row) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        _ = handle.write(line)


def _assert_cursor(state: BridgeState, path: Path, offset: int, inode: int | None) -> None:
    assert (state.transcript_path, state.transcript_offset, state.transcript_inode) == (
        str(path),
        offset,
        inode,
    )


@dataclass(slots=True)
class _FakeMcpBackend:
    sse_queue: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue)
    inbox_items: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    acked_ids: list[int] = field(default_factory=list[int])
    reported_batches: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    reported_runtime_states: list[dict[str, object]] = field(
        default_factory=list[dict[str, object]]
    )
    displayed_replies: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    seen_agent_uuids: list[str | None] = field(default_factory=list[str | None])
    seen_tool_calls: list[tuple[str, dict[str, object]]] = field(
        default_factory=list[tuple[str, dict[str, object]]]
    )
    transcript_emitted: asyncio.Event = field(default_factory=asyncio.Event)

    def _tool_result(self, tool: str, args: dict[str, object]) -> dict[str, object]:
        self.seen_tool_calls.append((tool, args))
        if tool == "get_status":
            return {"alias": 12, "uuid": "agent-uuid-12"}
        assert "agent_alias" not in args
        if tool == "get_inbox":
            return {"messages": list(self.inbox_items)}
        if tool == "ack_inbox":
            raw_ids = args.get("inbox_ids")
            if is_object_list(raw_ids):
                self.acked_ids.extend(
                    x for x in raw_ids if isinstance(x, int) and not isinstance(x, bool)
                )
            self.inbox_items.clear()
            return {"acked": len(self.acked_ids)}
        if tool == "report_work_steps":
            self.reported_batches.append(args)
            return {"ok": True}
        if tool == "report_runtime_state":
            self.reported_runtime_states.append(args)
            return {"ok": True}
        if tool == "display_to_user":
            self.displayed_replies.append(args)
            self.transcript_emitted.set()
            return {"ok": True}
        raise AssertionError(f"unexpected MCP tool call {tool}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        raw_client = object_of(request.headers.get, "x-meiva-agent-uuid")
        self.seen_agent_uuids.append(raw_client if isinstance(raw_client, str) else None)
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


def test_transcript_projector_tails_incrementally_across_restarts(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    store = BridgeStateStore(tmp_path / "bridge_state.json")
    adapter = AntigravityRuntimeAdapter(port=FakeAgyConversationPort(), make_uuid=lambda: "m1")

    _append_jsonl(
        transcript_path,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-15T10:00:00Z",
            "content": "Please run pytest",
        },
    )
    partial_prefix = '{"type": "PLANNER_RESPONSE"'
    with transcript_path.open("a", encoding="utf-8") as handle:
        _ = handle.write(partial_prefix)

    projector1 = TranscriptProjector(
        adapter=adapter, transcript_path=transcript_path, session_id="conv-1"
    )
    res1 = projector1.poll(store.load(), pending_inbox_prompts={41: "Please run pytest"})
    store.save(res1.next_state)
    assert res1.next_state.active_inbox_id == 41
    assert res1.next_state.active_turn_key == "inbox:41"
    assert res1.batches == ()

    full_line = json.dumps(
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T10:00:01Z",
            "thinking": "Running pytest",
            "meiva_reasoning_ms": 400,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
        }
    )
    assert full_line.startswith(partial_prefix)
    rest_of_line = full_line[len(partial_prefix) :] + "\n"
    with transcript_path.open("a", encoding="utf-8") as handle:
        _ = handle.write(rest_of_line)
    _append_jsonl(
        transcript_path,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-15T10:00:03Z",
            "content": "All tests passed.",
        },
    )

    projector2 = TranscriptProjector(
        adapter=adapter, transcript_path=transcript_path, session_id="conv-1"
    )
    res2 = projector2.poll(store.load())
    store.save(res2.next_state)
    assert len(res2.batches) == 1
    assert res2.batches[0].turn_key == "inbox:41"
    assert [s.kind for s in res2.batches[0].steps] == ["agent_reasoning", "agent_code"]
    assert len(res2.replies) == 1
    assert res2.replies[0].content == "All tests passed."
    assert res2.replies[0].inbox_id == 41

    res3 = projector2.poll(store.load())
    assert res3.batches == ()
    assert res3.replies == ()


def _assert_service_outputs(port: FakeAgyConversationPort, backend: _FakeMcpBackend) -> None:
    assert len(port.sent_messages) == 1
    assert port.sent_messages[0].session_id == "conv-live"
    assert port.sent_messages[0].text == "Check status and report"
    assert backend.acked_ids == [101]
    assert len(backend.reported_batches) == 1
    assert backend.reported_batches[0]["turn_key"] == "inbox:101"
    assert len(backend.displayed_replies) == 1
    assert backend.displayed_replies[0]["content"] == "Everything looks green."
    assert backend.displayed_replies[0]["inbox_id"] == 101
    assert backend.seen_agent_uuids
    assert "agent-uuid-12" in backend.seen_agent_uuids
    assert all(tool != "subscribe_events" for tool, _ in backend.seen_tool_calls)


async def test_external_bridge_service_wake_ack_work_steps_and_display(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    uuid_seq = iter([f"id-{n}" for n in range(1, 50)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_TOKEN,
            http_client=http,
        )
        adapter = AntigravityRuntimeAdapter(port=port, make_uuid=lambda: next(uuid_seq))
        service = ExternalBridgeService(
            config=ExternalBridgeConfig(
                mcp_url="https://meiva.example/mcp",
                agent_alias=12,
                agent_uuid=None,
                label=None,
                session_id="conv-live",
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

        stop_event = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            _ = group.create_task(service.run(stop_event=stop_event))
            try:
                backend.inbox_items.append(
                    {"id": 101, "from_principal": "user", "content": "Check status and report"}
                )
                sse_payload = json.dumps(
                    {
                        "event_type": "inbox_message",
                        "payload": {
                            "inbox_id": 101,
                            "from_principal": "user",
                            "content": "Check status and report",
                        },
                    }
                )
                await backend.sse_queue.put(
                    f"id: 1\nevent: inbox_message\ndata: {sse_payload}\n\n".encode()
                )
                while not port.sent_messages or 101 not in backend.acked_ids:
                    await asyncio.sleep(0.01)

                _append_jsonl(
                    transcript_path,
                    {
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-15T10:00:01Z",
                        "content": "Check status and report",
                    },
                )
                _append_jsonl(
                    transcript_path,
                    {
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "step_index": 1,
                        "created_at": "2026-12-15T10:00:02Z",
                        "thinking": "Inspecting status",
                        "meiva_reasoning_ms": 300,
                        "content": "Everything looks green.",
                    },
                )
                _ = await asyncio.wait_for(backend.transcript_emitted.wait(), timeout=2.0)
            finally:
                stop_event.set()
                await backend.sse_queue.put(None)

    _assert_service_outputs(port, backend)


def test_read_eof_cursor_computes_last_newline_offset_and_inode(tmp_path: Path) -> None:
    missing = tmp_path / "missing.jsonl"
    assert read_eof_cursor(missing) is None

    transcript_path = tmp_path / "transcript.jsonl"
    _ = transcript_path.write_bytes(b"")
    assert read_eof_cursor(transcript_path) == (0, transcript_path.stat().st_ino)

    _ = transcript_path.write_bytes(b'{"type": "USER_INPUT"')
    assert read_eof_cursor(transcript_path) == (0, transcript_path.stat().st_ino)

    complete = b'{"type": "USER_INPUT"}\n{"type": "PLANNER_RESPONSE"}\n'
    _ = transcript_path.write_bytes(complete + b'{"partial": true')
    assert read_eof_cursor(transcript_path) == (len(complete), transcript_path.stat().st_ino)


def _make_bridge_service(
    *,
    transcript_path: Path,
    state_store: BridgeStateStore,
    backend: _FakeMcpBackend,
    port: FakeAgyConversationPort,
    http_client: httpx.AsyncClient,
    start_from_end: bool,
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
            session_id="conv-eof",
            transcript_path=transcript_path,
            poll_interval_s=0.02,
            ack_timing="after",
            start_from_end=start_from_end,
        ),
        mcp=mcp,
        adapter=adapter,
        state_store=state_store,
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: next(uuid_seq),
    )


def _seed_fresh_history(transcript_path: Path) -> tuple[int, int]:
    for index in range(472):
        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": index,
                "created_at": "2026-12-15T09:00:01Z",
                "content": f"Old answer {index}",
            },
        )
    return transcript_path.stat().st_size, transcript_path.stat().st_ino


async def test_external_bridge_from_end_skips_history_only_on_fresh_state(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    historical_size, expected_ino = _seed_fresh_history(transcript_path)

    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        boot_state = await service.bootstrap()
        _assert_cursor(boot_state, transcript_path, historical_size, expected_ino)
        assert state_store.load() == boot_state

        assert await service.drain_inbox_once() == 0
        assert await service.project_once() == (0, 0)
        assert (backend.reported_batches, backend.displayed_replies) == ([], [])

        backend.inbox_items.append({"id": 101, "content": "New question after attach"})
        assert await service.drain_inbox_once() == 1
        _append_jsonl(
            transcript_path,
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-15T10:00:00Z",
                "content": "New question after attach",
            },
        )
        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 472,
                "created_at": "2026-12-15T10:00:01Z",
                "thinking": "Preparing reply",
                "meiva_reasoning_ms": 200,
                "content": "New answer after attach",
            },
        )
        steps, replies = await service.project_once()
        assert (steps, replies) == (1, 1)
        assert _reply_contents(backend) == ["New answer after attach"]
        assert backend.displayed_replies[0]["inbox_id"] == 101
        assert await service.project_once() == (0, 0)

        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 473,
                "created_at": "2026-12-15T10:00:05Z",
                "thinking": "Preparing second reply",
                "meiva_reasoning_ms": 150,
                "content": "Answer during restart",
            },
        )
        restarted = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        restarted_state = await restarted.bootstrap()
        assert restarted_state.transcript_offset < transcript_path.stat().st_size
        assert await restarted.project_once() == (1, 1)
        assert _reply_contents(backend) == [
            "New answer after attach",
            "Answer during restart",
        ]


async def test_external_bridge_from_end_no_newline_and_missing_file(tmp_path: Path) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        missing_service = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        missing_state = await missing_service.bootstrap()
        assert missing_state.transcript_offset == 0
        assert missing_state.transcript_inode is None

        _ = transcript_path.write_text('{"type": "PLANNER_RESPONSE"', encoding="utf-8")
        partial_store = BridgeStateStore(tmp_path / "partial_state.json")
        partial_service = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=partial_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        partial_state = await partial_service.bootstrap()
        assert partial_state.transcript_offset == 0
        assert partial_state.transcript_inode == transcript_path.stat().st_ino

        full_line = json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-15T10:00:00Z",
                "content": "Completed after restart",
            }
        )
        _ = transcript_path.write_text(full_line + "\n", encoding="utf-8")
        restarted = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=partial_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        _ = await restarted.bootstrap()
        assert await restarted.project_once() == (0, 1)
        assert [r["content"] for r in backend.displayed_replies] == ["Completed after restart"]


async def test_external_bridge_from_end_same_file_resumes_from_saved_offset(
    tmp_path: Path,
) -> None:
    transcript_path = tmp_path / "transcript.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")
    _append_jsonl(
        transcript_path,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T09:00:00Z",
            "content": "Initial reply",
        },
    )

    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        service = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        first_state = await service.bootstrap()
        saved_offset = first_state.transcript_offset
        assert saved_offset == transcript_path.stat().st_size

        _append_jsonl(
            transcript_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 2,
                "created_at": "2026-12-15T09:05:00Z",
                "thinking": "Written while stopped",
                "meiva_reasoning_ms": 120,
                "content": "Unread tail reply",
            },
        )
        restarted = _make_bridge_service(
            transcript_path=transcript_path,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        resumed_state = await restarted.bootstrap()
        assert resumed_state.transcript_path == str(transcript_path)
        assert resumed_state.transcript_offset == saved_offset
        assert resumed_state.transcript_inode == transcript_path.stat().st_ino
        assert await restarted.project_once() == (1, 1)
        assert [r["content"] for r in backend.displayed_replies] == ["Unread tail reply"]


async def test_external_bridge_from_end_path_change_seeks_to_eof(tmp_path: Path) -> None:
    old_transcript = tmp_path / "transcript.jsonl"
    new_transcript = tmp_path / "transcript_full.jsonl"
    state_store = BridgeStateStore(tmp_path / "bridge_state.json")

    _append_jsonl(
        old_transcript,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T09:00:00Z",
            "content": "Old compact reply",
        },
    )
    _append_jsonl(
        new_transcript,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-15T08:00:00Z",
            "content": "Historical user turn",
        },
    )
    _append_jsonl(
        new_transcript,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T08:00:02Z",
            "thinking": "Historical reasoning",
            "meiva_reasoning_ms": 250,
            "content": "Historical reply that must not replay",
        },
    )
    new_eof_size = new_transcript.stat().st_size
    new_inode = new_transcript.stat().st_ino

    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        old_service = _make_bridge_service(
            transcript_path=old_transcript,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        old_boot = await old_service.bootstrap()
        assert old_boot.transcript_path == str(old_transcript)
        assert old_boot.transcript_offset == old_transcript.stat().st_size

        switched_service = _make_bridge_service(
            transcript_path=new_transcript,
            state_store=state_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        switched_boot = await switched_service.bootstrap()
        _assert_cursor(switched_boot, new_transcript, new_eof_size, new_inode)
        assert state_store.load().transcript_path == str(new_transcript)
        assert await switched_service.project_once() == (0, 0)
        assert backend.reported_batches == []
        assert backend.displayed_replies == []

        _append_jsonl(
            new_transcript,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 2,
                "created_at": "2026-12-15T10:00:00Z",
                "thinking": "Live reasoning",
                "meiva_reasoning_ms": 180,
                "content": "Live reply on new transcript",
            },
        )
        assert await switched_service.project_once() == (1, 1)
        assert [r["content"] for r in backend.displayed_replies] == ["Live reply on new transcript"]


async def test_external_bridge_from_end_legacy_state_without_transcript_path(
    tmp_path: Path,
) -> None:
    old_transcript = tmp_path / "transcript.jsonl"
    new_transcript = tmp_path / "transcript_full.jsonl"
    _append_jsonl(
        old_transcript,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T09:00:00Z",
            "content": "Already processed",
        },
    )
    old_size = old_transcript.stat().st_size
    old_inode = old_transcript.stat().st_ino

    _append_jsonl(
        new_transcript,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-15T08:30:00Z",
            "content": "Old full prompt",
        },
    )
    _append_jsonl(
        new_transcript,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-15T08:30:01Z",
            "thinking": "Old full thinking",
            "meiva_reasoning_ms": 300,
            "content": "Old full reply",
        },
    )
    new_eof_size = new_transcript.stat().st_size
    new_inode = new_transcript.stat().st_ino
    assert new_inode != old_inode

    legacy_payload = {
        "provider": "antigravity",
        "agent_alias": 12,
        "agent_uuid": "agent-uuid-12",
        "session_id": "conv-eof",
        "transcript_offset": old_size,
        "transcript_inode": old_inode,
    }

    same_file_state_path = tmp_path / "legacy_same_state.json"
    _ = same_file_state_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    same_store = BridgeStateStore(same_file_state_path)
    assert same_store.load().transcript_path is None

    _append_jsonl(
        old_transcript,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-15T09:05:00Z",
            "content": "Tail reply before upgrade",
        },
    )

    backend = _FakeMcpBackend()
    port = FakeAgyConversationPort()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as http:
        same_service = _make_bridge_service(
            transcript_path=old_transcript,
            state_store=same_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        same_boot = await same_service.bootstrap()
        _assert_cursor(same_boot, old_transcript, old_size, old_inode)
        assert await same_service.project_once() == (0, 1)
        assert _reply_contents(backend) == ["Tail reply before upgrade"]

        switched_state_path = tmp_path / "legacy_switched_state.json"
        _ = switched_state_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
        switched_store = BridgeStateStore(switched_state_path)

        backend.displayed_replies.clear()
        backend.reported_batches.clear()
        switched_service = _make_bridge_service(
            transcript_path=new_transcript,
            state_store=switched_store,
            backend=backend,
            port=port,
            http_client=http,
            start_from_end=True,
        )
        switched_boot = await switched_service.bootstrap()
        _assert_cursor(switched_boot, new_transcript, new_eof_size, new_inode)
        assert await switched_service.project_once() == (0, 0)
        assert backend.reported_batches == []
        assert backend.displayed_replies == []

        _append_jsonl(
            new_transcript,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 2,
                "created_at": "2026-12-15T10:10:00Z",
                "content": "Post-upgrade reply",
            },
        )
        assert await switched_service.project_once() == (0, 1)
        assert _reply_contents(backend) == ["Post-upgrade reply"]
