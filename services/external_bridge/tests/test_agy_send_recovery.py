from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Literal

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AntigravityServer, HttpAgyConversationPort
from services.external_bridge.core import (
    BridgeStateStore,
    ExternalBridgeConfig,
    ExternalBridgeService,
    McpStreamableClient,
)
from services.external_bridge.providers.antigravity import AntigravityRuntimeAdapter

type _Fault = Literal[
    "read_timeout", "first_403", "write_error", "persistent_403", "lost_responses"
]

_OBJ = TypeAdapter(dict[str, object])
_IDS = TypeAdapter(list[int])
_TEXT_ITEMS = TypeAdapter(list[dict[str, str]])
_CASCADE = "0190a000-0000-7000-8000-000000000018"
_MCP = "http://127.0.0.1:8280/mcp"
_OLD_SERVER = AntigravityServer("127.0.0.1:7001", "old-fixture")
_NEW_SERVER = AntigravityServer("127.0.0.1:7002", "new-fixture")


class _LostResponse(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"stepIndex":'
        raise httpx.ReadTimeout("app accepted the input but the response did not finish")


@dataclass(slots=True)
class _WakeStream(httpx.AsyncByteStream):
    handled: asyncio.Event
    stop: asyncio.Event

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'id: 1\nevent: wake\ndata: {"event_type":"inbox_message"}\n\n'
        self.handled.set()
        _ = await self.stop.wait()


@dataclass(slots=True)
class _BridgeTransport:
    fault: _Fault
    stop: asyncio.Event
    handled: asyncio.Event = field(default_factory=asyncio.Event)
    inbox: dict[int, str] = field(default_factory=lambda: {41: "head"})
    acked: list[int] = field(default_factory=list[int])
    rejected_ids: frozenset[int] = frozenset({41})
    transcript: Path | None = None
    reads: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    publications: list[tuple[str, object]] = field(default_factory=list[tuple[str, object]])
    sends: list[tuple[int | None, str, str]] = field(
        default_factory=list[tuple[int | None, str, str]]
    )
    accepted: list[str] = field(default_factory=list[str])
    discoveries: int = 0

    def discover(self, timeout: float) -> AntigravityServer:
        assert timeout == 5.0
        self.discoveries += 1
        return _OLD_SERVER if self.discoveries == 1 else _NEW_SERVER

    def _send(self, request: httpx.Request, body: dict[str, object]) -> httpx.Response:
        message_id = body["clientMessageId"]
        assert isinstance(message_id, str)
        assert body["cascadeId"] == _CASCADE
        text = _TEXT_ITEMS.validate_python(body["items"])[0]["text"]
        self.sends.append((request.url.port, message_id, text))
        server = _OLD_SERVER if len(self.sends) == 1 else _NEW_SERVER
        assert request.headers["x-codeium-csrf-token"] == server.csrf_token
        if self.fault == "persistent_403" and _inbox_id(message_id) in self.rejected_ids:
            return httpx.Response(403)
        if len(self.sends) == 1:
            if self.fault == "read_timeout":
                self.accepted.append(message_id)
                return httpx.Response(200, stream=_LostResponse())
            if self.fault == "first_403":
                return httpx.Response(403)
            if self.fault == "write_error":
                raise httpx.WriteError(
                    "could not write to the original app endpoint", request=request
                )
        return self._accept_input(message_id, text)

    def _accept_input(self, message_id: str, text: str) -> httpx.Response:
        if self.fault == "lost_responses":
            # The mock accepts each ID once and loses the response to every attempt.
            if message_id not in self.accepted:
                self.accepted.append(message_id)
            return httpx.Response(200, stream=_LostResponse())
        self.accepted.append(message_id)
        if self.fault == "persistent_403" and self.transcript is not None:
            _record_accepted_turn(self.transcript, text)
        return httpx.Response(200, json={"stepIndex": 17})

    def _mcp_result(self, tool: str, args: dict[str, object]) -> dict[str, object]:
        if tool == "get_status":
            return {"alias": 18, "uuid": "fixture-agent-18"}
        if tool == "get_inbox":
            return self._get_inbox(args)
        if tool == "ack_inbox":
            keys = _IDS.validate_python(args["inbox_ids"])
            for key in keys:
                attempts = [send for send in self.sends if _inbox_id(send[1]) == key]
                assert len(attempts) == (1 if self.fault == "persistent_403" else 2)
                assert attempts[-1][1] in self.accepted
                self.acked.append(key)
                del self.inbox[key]
            return {"acked": len(keys)}
        if tool in {"report_work_steps", "display_to_user"}:
            self.publications.append((tool, args.get("inbox_id")))
        else:
            assert tool == "report_runtime_state"
        return {}

    def _get_inbox(self, args: dict[str, object]) -> dict[str, object]:
        assert args["unread_only"] is True
        cursor = args["after_id"]
        limit = args["limit"]
        assert isinstance(cursor, int) and isinstance(limit, int)
        self.reads.append((cursor, limit))
        return {
            "messages": [
                {"id": key, "content": text, "from_principal": "user"}
                for key, text in sorted(self.inbox.items())
                if key > cursor
            ][:limit]
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "GetCascadeTrajectory":
            return httpx.Response(200, json={"status": "CASCADE_RUN_STATUS_IDLE", "trajectory": {}})
        if name == "GetAllCascadeTrajectories":
            return httpx.Response(200, json={})
        if request.method == "GET":
            return httpx.Response(
                200,
                stream=_WakeStream(self.handled, self.stop),
                headers={"content-type": "text/event-stream"},
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        body = _OBJ.validate_python(object_of(json.loads, request.content))
        if name == "SendUserCascadeMessage":
            return self._send(request, body)
        assert str(request.url) == _MCP
        if body["method"] == "initialize":
            structured: dict[str, object] = {"protocolVersion": "2025-03-26"}
        else:
            params = _OBJ.validate_python(body["params"])
            structured = {
                "structuredContent": self._mcp_result(
                    str(params["name"]), _OBJ.validate_python(params["arguments"])
                ),
                "isError": False,
            }
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": structured},
            headers={"Mcp-Session-Id": "fixture-mcp-session"},
        )


def _inbox_id(message_id: str) -> int:
    return int(message_id.removeprefix("meiva-inbox-").partition("-")[0])


def _record_accepted_turn(transcript: Path, text: str) -> None:
    transcript.parent.mkdir(parents=True, exist_ok=True)
    rows = (
        {"type": "USER_INPUT", "content": text},
        {
            "type": "PLANNER_RESPONSE",
            "thinking": "Plan the reply",
            "tool_calls": [{"name": "read_file", "args": {"Path": "fixture.txt"}}],
        },
        {"type": "PLANNER_RESPONSE", "content": "Reply to the accepted item"},
    )
    with transcript.open("a", encoding="utf-8") as output:
        for index, row in enumerate(rows):
            _ = output.write(
                json.dumps(
                    {
                        **row,
                        "status": "DONE",
                        "step_index": index,
                        "created_at": f"2026-12-18T00:00:0{index}Z",
                    }
                )
                + "\n"
            )


async def _run_bridge(
    transport: _BridgeTransport, tmp_path: Path, *, uuid_prefix: str = "fixture"
) -> BridgeStateStore:
    store = BridgeStateStore(tmp_path / "bridge_state.json")
    ids = count(1)

    def make_uuid() -> str:
        return f"{uuid_prefix}-{next(ids)}"

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport.handle)) as client:
        config = ExternalBridgeConfig(
            mcp_url=_MCP,
            agent_alias=18,
            agent_uuid=None,
            label=None,
            session_id=_CASCADE,
            transcript_path=(
                tmp_path
                / ".gemini/antigravity/brain"
                / _CASCADE
                / ".system_generated/logs/transcript_full.jsonl"
            ),
            start_from_end=True,
        )
        transport.transcript = config.transcript_path
        bridge = ExternalBridgeService(
            config=config,
            mcp=McpStreamableClient(
                mcp_url=_MCP, token_provider=lambda: "fixture", http_client=client
            ),
            adapter=AntigravityRuntimeAdapter(
                port=HttpAgyConversationPort(
                    http_client=client, discover_server=transport.discover
                ),
                make_uuid=make_uuid,
            ),
            state_store=store,
            clock=lambda: datetime(2026, 12, 18, tzinfo=UTC),
            make_uuid=make_uuid,
        )
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(bridge.run(transport.stop))
            _ = await transport.handled.wait()
            transport.stop.set()
    return store


@pytest.mark.parametrize("fault", ["read_timeout", "first_403", "write_error"])
async def test_dynamic_send_retries_in_the_same_bridge_before_ack(
    fault: _Fault, tmp_path: Path
) -> None:
    transport = _BridgeTransport(fault, asyncio.Event())
    store = await _run_bridge(transport, tmp_path)

    message_id = "meiva-inbox-41-fixture-1"
    assert transport.sends == [(7001, message_id, "head"), (7002, message_id, "head")]
    assert transport.discoveries == 2
    assert transport.accepted == [message_id] * (2 if fault == "read_timeout" else 1)
    assert transport.acked == [41]
    assert transport.inbox == {}
    assert store.load().last_acked_inbox_id == 41


@pytest.mark.parametrize(
    ("inbox", "rejected_ids"),
    [
        pytest.param({41: "head", 42: "tail"}, frozenset({41}), id="persistent-head"),
        pytest.param({41: "same", 42: "same"}, frozenset({41}), id="same-text"),
        pytest.param(
            {**dict.fromkeys(range(41, 91), "head"), 91: "tail"},
            frozenset(range(41, 91)),
            id="full-page",
        ),
    ],
)
async def test_rejected_head_exits_before_sending_or_projecting_later_items(
    tmp_path: Path, inbox: dict[int, str], rejected_ids: frozenset[int]
) -> None:
    transport = _BridgeTransport(
        "persistent_403", asyncio.Event(), inbox=dict(inbox), rejected_ids=rejected_ids
    )
    with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="SendUserCascadeMessage.*403")):
        _ = await _run_bridge(transport, tmp_path)

    message_id = "meiva-inbox-41-fixture-1"
    assert transport.sends == [(7001, message_id, inbox[41]), (7002, message_id, inbox[41])]
    assert transport.reads == [(0, 50)]
    assert transport.accepted == []
    assert transport.acked == []
    assert transport.inbox == inbox
    assert transport.publications == []
    assert not transport.handled.is_set()
    state = BridgeStateStore(tmp_path / "bridge_state.json").load()
    assert state.pending_inbox_prompts == ((41, inbox[41]),)
    assert state.last_acked_inbox_id == 0


async def test_lost_responses_keep_the_id_within_each_bridge_run(tmp_path: Path) -> None:
    transport = _BridgeTransport("lost_responses", asyncio.Event(), inbox={41: "head", 42: "tail"})
    for prefix in ("fixture", "restarted"):
        with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="response did not finish")):
            _ = await _run_bridge(transport, tmp_path, uuid_prefix=prefix)

    first = "meiva-inbox-41-fixture-1"
    restarted = "meiva-inbox-41-restarted-1"
    assert transport.sends == [
        (7001, first, "head"),
        (7002, first, "head"),
        (7002, restarted, "head"),
        (7002, restarted, "head"),
    ]
    assert transport.accepted == [first, restarted]
    assert transport.reads == [(0, 50), (0, 50)]
    assert transport.acked == []
    assert transport.inbox == {41: "head", 42: "tail"}
    assert not transport.handled.is_set()
