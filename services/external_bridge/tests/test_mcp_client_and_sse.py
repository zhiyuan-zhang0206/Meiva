from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.peer_capability import AgentStatusRow
from base.api_contracts.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxPageResult,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AgyPreSubmitError
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    mcp_tools,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.callers import (
    ExternalCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    HostCapabilityService,
)
from services.agent_runner.external_mcp.protocol import McpService, McpTool, McpToolContext
from services.external_bridge.core.attached_sender import AttachedSender
from services.external_bridge.core.mcp_client import McpRpcError, McpStreamableClient

_TEST_BEARER = "bridge-" + hashlib.sha256(b"bridge-client-test").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


def _opt_hdr(request: httpx.Request, name: str) -> str | None:
    val = object_of(request.headers.get, name)
    return val if isinstance(val, str) else None


class _FakeSseStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


async def test_mcp_client_rpc_roundtrip_and_tool_error() -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    session_hdr_seen: list[str | None] = []
    client_hdr_seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {_TEST_BEARER}"
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        method = str(body.get("method"))
        rpc_id = body["id"]
        session_hdr_seen.append(_opt_hdr(request, "mcp-session-id"))
        client_hdr_seen.append(_opt_hdr(request, "x-meiva-agent-uuid"))
        if method == "initialize":
            calls.append((method, {}))
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "mcp-sess-1"},
            )
        assert method == "tools/call"
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        args = params.get("arguments")
        arg_dict = dict(args) if is_object_dict(args) else {}
        assert "agent_alias" not in arg_dict
        calls.append((tool_name, arg_dict))
        if tool_name == "get_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps({"messages": [{"id": 7}]})}
                        ],
                        "structuredContent": {"messages": [{"id": 7, "content": "ping"}]},
                        "isError": False,
                    },
                },
            )
        if tool_name == "set_steps":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "{}"}],
                        "structuredContent": {
                            "goal": arg_dict["goal"],
                            "steps": arg_dict["steps"],
                            "max_visible_items": 6,
                        },
                        "isError": False,
                    },
                },
            )
        if tool_name == "ack_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "unknown agent"}],
                        "isError": True,
                    },
                },
            )
        raise AssertionError(f"unexpected tool {tool_name}")

    counter = 0

    def next_rpc_id() -> int:
        nonlocal counter
        counter += 1
        return counter

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            next_rpc_id=next_rpc_id,
            agent_uuid="ext-uuid-1",
        )
        init_res = await client.initialize()
        assert init_res["protocolVersion"] == "2025-03-26"
        inbox = await client.get_inbox(limit=5)
        assert inbox == [{"id": 7, "content": "ping"}]
        steps_res = await client.set_steps(
            [{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1"
        )
        assert steps_res == {
            "goal": "Ship phase 1",
            "steps": [{"title": "Phase 1", "status": "in_progress"}],
            "max_visible_items": 6,
        }
        with pytest.raises(McpRpcError, match="unknown agent"):
            _ = await client.ack_inbox([7])

    assert session_hdr_seen[0] is None
    assert session_hdr_seen[1:] == ["mcp-sess-1"] * 3
    assert client_hdr_seen == ["ext-uuid-1"] * 4
    assert [name for name, _args in calls] == [
        "initialize",
        "get_inbox",
        "set_steps",
        "ack_inbox",
    ]
    assert calls[2][1] == {
        "caller": "ext-uuid-1",
        "goal": "Ship phase 1",
        "steps": [{"title": "Phase 1", "status": "in_progress"}],
    }


async def test_mcp_client_explicitly_names_the_caller_after_claim() -> None:
    calls: list[tuple[str, dict[str, object], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        rpc_id = body["id"]
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        raw_args = params.get("arguments")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        calls.append((tool_name, args, _opt_hdr(request, "x-meiva-agent-uuid")))
        if tool_name == "register_agent":
            structured: dict[str, object] = {"alias": 9001, "uuid": "ext-uuid-1"}
        else:
            structured = {"ok": True}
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

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
        )
        _ = await client.register_agent("Worker Alpha")
        client.agent_uuid = "ext-uuid-1"
        _ = await client.set_label("Worker Updated")
        _ = await client.display_to_user("Done", inbox_id=5)
        _ = await client.ask([{"title": "Proceed?"}], operation_key="ask-1")

    assert client.agent_uuid == "ext-uuid-1"
    assert [name for name, _args, _hdr in calls] == [
        "register_agent",
        "set_label",
        "display_to_user",
        "ask",
    ]
    for name, args, hdr in calls:
        assert "agent_alias" not in args
        if name == "register_agent":
            assert hdr is None
            assert args == {"label": "Worker Alpha"}
        else:
            assert hdr == args["caller"] == "ext-uuid-1"
    assert next(args for name, args, _hdr in calls if name == "ask") == {
        "caller": "ext-uuid-1",
        "questions": [{"title": "Proceed?"}],
        "operation_key": "ask-1",
    }


class _ContractBackend:
    async def caller_exists(self, agent_uuid: str) -> bool:
        return agent_uuid == "ext-uuid-1"

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return agent_uuid == "ext-uuid-1"

    async def create_subscription(
        self,
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        *,
        subscription_id: str | None = None,
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> dict[str, object]:
        del (
            agent_uuid,
            event_types,
            delivery_mode,
            webhook_url,
            hmac_secret,
            subscription_id,
            expires_at,
            prev_secret_until,
        )
        raise AssertionError("ask test does not subscribe to events")

    async def delete_subscription(self, subscription_id: str) -> bool:
        del subscription_id
        return False


async def test_mcp_client_ask_payload_passes_the_real_service_contract() -> None:
    seen: list[AskQuery] = []

    async def ask_handler(query: AskQuery, _context: McpToolContext) -> AskQuestionsResult:
        seen.append(query)
        return AskQuestionsResult(
            agent_alias=1,
            agent_uuid=query.caller,
            question_ids=list(range(1, len(query.questions) + 1)),
            operation_key=query.operation_key,
        )

    service = McpService(
        _ContractBackend(),
        tools=(McpTool.bind("ask", "Ask", AskQuery, AskQuestionsResult, ask_handler),),
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        response = await service.handle_jsonrpc(body, principal="fixture")
        assert response is not None
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
        )
        result = await client.ask(
            [{"title": "Proceed?"}, {"title": "Note", "content": "details"}],
            operation_key="ask-2",
        )

    assert result == {
        "agent_alias": 1,
        "agent_uuid": "ext-uuid-1",
        "question_ids": [1, 2],
        "operation_key": "ask-2",
    }
    assert len(seen) == 1
    assert [item.title for item in seen[0].questions] == ["Proceed?", "Note"]


class _ContractService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, ExternalCaller | None]] = []

    async def register_agent(self, label: str) -> RegisterAgentResult:
        self.calls.append(("register_agent", label, None))
        return RegisterAgentResult(alias=1, uuid="ext-uuid-1", label=label)

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        self.calls.append(("set_label", query, caller))
        return SetLabelResult(agent_alias=1, agent_uuid=query.caller, label=query.label)

    async def read_peer_status(self, agent: int | str, caller: ExternalCaller) -> AgentStatusRow:
        self.calls.append(("get_status", agent, caller))
        return AgentStatusRow(uuid="ext-uuid-1", alias=1, label="Lead", status="idling")

    async def get_inbox(self, query: GetInboxQuery, caller: ExternalCaller) -> InboxPageResult:
        self.calls.append(("get_inbox", query, caller))
        return InboxPageResult.model_validate(
            {
                "agent_uuid": query.caller,
                "messages": [
                    {
                        "id": 7,
                        "operation_id": "a" * 64,
                        "content": "input",
                        "delivery": "steer",
                    }
                ],
            }
        )

    async def ack_inbox(self, query: AckInboxQuery, caller: ExternalCaller) -> InboxAckResult:
        self.calls.append(("ack_inbox", query, caller))
        return InboxAckResult(agent_uuid=query.caller, acked=len(query.inbox_ids))

    async def display_to_user(
        self, query: DisplayToUserQuery, caller: ExternalCaller
    ) -> DisplayToUserResult:
        self.calls.append(("display_to_user", query, caller))
        return DisplayToUserResult.model_validate(
            {
                "agent_uuid": query.caller,
                "display_id": 9,
                "content": query.content,
                "suggestions": list(query.suggestions or ()),
                "created_at": "2026-12-15T12:00:00Z",
                "inbox_id": query.inbox_id,
                "operation_key": query.operation_key,
            }
        )

    async def ask(self, query: AskQuery, caller: ExternalCaller) -> AskQuestionsResult:
        self.calls.append(("ask", query, caller))
        return AskQuestionsResult(
            agent_alias=1,
            agent_uuid=query.caller,
            question_ids=[1],
            operation_key=query.operation_key,
        )

    async def set_steps(self, query: SetStepsQuery, caller: ExternalCaller) -> StepsResult:
        self.calls.append(("set_steps", query, caller))
        return StepsResult.model_validate(
            {
                "agent_alias": 1,
                "agent_uuid": query.caller,
                "goal": query.goal,
                "steps": [
                    {
                        "title": item.title,
                        "status": item.status,
                        "status_changed_at": "2026-12-15T12:00:00Z",
                    }
                    for item in query.steps
                ],
                "updated_at": None,
                "max_visible_items": 6,
            }
        )


def _assert_client_result_values(
    *,
    registered: dict[str, object],
    relabeled: dict[str, object],
    status: dict[str, object],
    inbox: list[dict[str, object]],
    acked: int,
    displayed: dict[str, object],
    asked: dict[str, object],
    steps: dict[str, object],
) -> None:
    assert registered == {"alias": 1, "uuid": "ext-uuid-1", "label": "Worker Alpha"}
    assert relabeled == {"agent_alias": 1, "agent_uuid": "ext-uuid-1", "label": "Worker Updated"}
    assert status == {"uuid": "ext-uuid-1", "alias": 1, "label": "Lead", "status": "idling"}
    assert [item["id"] for item in inbox] == [7]
    assert acked == 2
    assert displayed["display_id"] == 9
    assert displayed["content"] == "Done"
    assert displayed["suggestions"] == ["yes"]
    assert asked == {
        "agent_alias": 1,
        "agent_uuid": "ext-uuid-1",
        "question_ids": [1],
        "operation_key": "ask-1",
    }
    assert steps["goal"] == "Ship"
    assert steps["steps"] == [
        {
            "title": "Phase 1",
            "status": "in_progress",
            "status_changed_at": "2026-12-15T12:00:00Z",
        }
    ]
    assert steps["max_visible_items"] == 6


def _assert_client_call_names(service: _ContractService) -> dict[int, object]:
    assert [name for name, _value, _caller in service.calls] == [
        "register_agent",
        "set_label",
        "get_status",
        "get_inbox",
        "ack_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "set_steps",
    ]
    calls = {index: value for index, (_name, value, _caller) in enumerate(service.calls)}
    assert calls[0] == "Worker Alpha"
    assert calls[2] == 405
    return calls


def _assert_client_self_queries(calls: dict[int, object]) -> None:
    set_label = calls[1]
    assert isinstance(set_label, SetLabelQuery)
    assert set_label.label == "Worker Updated"
    inbox = calls[3]
    assert isinstance(inbox, GetInboxQuery)
    assert (
        inbox.caller,
        inbox.unread_only,
        inbox.after_id,
        inbox.limit,
        inbox.binding_id,
        inbox.cascade_id,
    ) == ("ext-uuid-1", False, 7, 5, "a" * 32, "cascade")
    ack = calls[4]
    assert isinstance(ack, AckInboxQuery)
    assert ack.inbox_ids == [7, 8]
    assert ack.native_key is None
    bound_ack = calls[5]
    assert isinstance(bound_ack, AckInboxQuery)
    assert (
        bound_ack.inbox_ids,
        bound_ack.binding_id,
        bound_ack.cascade_id,
        bound_ack.native_key,
    ) == ([7], "a" * 32, "cascade", "native-key")
    display = calls[6]
    assert isinstance(display, DisplayToUserQuery)
    assert (
        display.content,
        display.suggestions,
        display.inbox_id,
        display.operation_key,
        display.native_key,
        display.binding_id,
        display.cascade_id,
    ) == ("Done", ["yes"], 3, "op-1", "native-1", "a" * 32, "cascade")


def _assert_client_ask_and_steps_queries(calls: dict[int, object]) -> None:
    ask = calls[7]
    assert isinstance(ask, AskQuery)
    assert [item.title for item in ask.questions] == ["Proceed?"]
    steps = calls[8]
    assert isinstance(steps, SetStepsQuery)
    assert steps.goal == "Ship"
    assert [item.title for item in steps.steps] == ["Phase 1"]


def _assert_client_caller_rules(service: _ContractService) -> None:
    callers = {name: caller for name, _value, caller in service.calls}
    assert callers["register_agent"] is None
    assert callers["get_status"] is not None
    assert callers["get_status"].caller is None
    for name in (
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "set_steps",
    ):
        caller = callers[name]
        assert caller is not None, name
        assert (caller.caller, caller.client_principal, caller.client_pairing) == (
            "ext-uuid-1",
            "fixture",
            "test-pairing",
        ), name


def _assert_contract_results(
    service: _ContractService,
    *,
    registered: dict[str, object],
    relabeled: dict[str, object],
    status: dict[str, object],
    inbox: list[dict[str, object]],
    acked: int,
    displayed: dict[str, object],
    asked: dict[str, object],
    steps: dict[str, object],
) -> None:
    _assert_client_result_values(
        registered=registered,
        relabeled=relabeled,
        status=status,
        inbox=inbox,
        acked=acked,
        displayed=displayed,
        asked=asked,
        steps=steps,
    )
    calls = _assert_client_call_names(service)
    _assert_client_self_queries(calls)
    _assert_client_ask_and_steps_queries(calls)
    _assert_client_caller_rules(service)


async def test_mcp_client_tool_methods_pass_the_real_service_contracts() -> None:
    service = _ContractService()
    mcp_service = McpService(
        _ContractBackend(),
        tools=mcp_tools(cast(HostCapabilityService, service)),
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        response = await mcp_service.handle_jsonrpc(
            body,
            principal="fixture",
            caller_header=_opt_hdr(request, "x-meiva-agent-uuid"),
            client_pairing=_opt_hdr(request, "x-meiva-client-pairing"),
        )
        assert response is not None
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        registered = await client.register_agent("Worker Alpha")
        relabeled = await client.set_label("Worker Updated")
        status = await client.get_status(405)
        inbox = await client.get_inbox(unread_only=False, after_id=7, limit=5)
        acked = await client.ack_inbox([7, 8])
        await client.ack_client_inbox(7, native_key="native-key")
        displayed = await client.display_to_user(
            "Done",
            suggestions=["yes"],
            inbox_id=3,
            operation_key="op-1",
            native_key="native-1",
        )
        asked = await client.ask([{"title": "Proceed?"}], operation_key="ask-1")
        steps = await client.set_steps([{"title": "Phase 1", "status": "in_progress"}], goal="Ship")
        with pytest.raises(McpRpcError):
            _ = await client.call_tool(
                "set_label",
                {"caller": "ext-uuid-1", "label": "x", "extra": True},
            )
        with pytest.raises(McpRpcError):
            _ = await client.call_tool("set_label", {"label": "x"})

    _assert_contract_results(
        service,
        registered=registered,
        relabeled=relabeled,
        status=status,
        inbox=inbox,
        acked=acked,
        displayed=displayed,
        asked=asked,
        steps=steps,
    )


async def test_mcp_client_clearing_steps_omits_goal() -> None:
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        params = body.get("params")
        assert is_object_dict(params)
        args = params.get("arguments")
        assert is_object_dict(args)
        calls.append(dict(args))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": {
                        "goal": None,
                        "steps": [],
                        "max_visible_items": 6,
                    },
                    "isError": False,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
        )
        result = await client.set_steps([], goal=None)

    assert calls == [{"caller": "ext-uuid-1", "steps": []}]
    assert result == {"goal": None, "steps": [], "max_visible_items": 6}


async def test_mcp_client_sse_tracks_last_event_id_on_reconnect() -> None:
    seen_last_ids: list[str | None] = []
    seen_agent_uuids: list[str | None] = []
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        assert request.method == "GET"
        seen_last_ids.append(_opt_hdr(request, "last-event-id"))
        seen_agent_uuids.append(_opt_hdr(request, "x-meiva-agent-uuid"))
        if attempt == 1:
            stream = _FakeSseStream(
                [
                    b'id: 10\nevent: inbox_message\ndata: {"event_type":"inbox_message"}\n\n',
                ]
            )
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        stream = _FakeSseStream(
            [
                b": keepalive\n\n",
                b'id: 11\nevent: inbox_message\ndata: {"event_type":"inbox_message","id":2}\n\n',
            ]
        )
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="ext-uuid-1",
        )
        client.session_id = "mcp-sess-2"
        first_batch = [ev async for ev in client.iter_sse_events("ext-uuid-1", last_event_id=0)]
        assert len(first_batch) == 1
        assert first_batch[0].event == "inbox_message"
        assert first_batch[0].id == 10
        assert first_batch[0].data == {"event_type": "inbox_message"}
        next_cursor = first_batch[0].id or 0
        second_batch = [
            ev async for ev in client.iter_sse_events("ext-uuid-1", last_event_id=next_cursor)
        ]
        assert len(second_batch) == 1
        assert second_batch[0].event == "inbox_message"
        assert second_batch[0].id == 11

    assert seen_last_ids == [None, "10"]
    assert seen_agent_uuids == ["ext-uuid-1", "ext-uuid-1"]


class _ClientHome:
    def __init__(self) -> None:
        self.pending = True
        self.items = [{"id": 1, "operation_id": "c" * 64, "content": "input", "delivery": "steer"}]
        self.lose_ack = False
        self.ack_keys: list[object] = []
        self.sent: list[str] = []
        self.acked = asyncio.Event()

    def wire(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-meiva-client-pairing"] == "test-pairing"
        if req.method == "GET":
            assert req.url.params["binding_id"] == "a" * 32
            return httpx.Response(
                200,
                stream=_FakeSseStream(
                    [b": subscribed\n\n", b'data: {"event_type":"inbox_hint"}\n']
                ),
            )
        call = _OBJ.validate_json(req.content)
        params = _OBJ.validate_python(call["params"])
        args = _OBJ.validate_python(params["arguments"])
        assert args["binding_id"] == "a" * 32 and args["cascade_id"] == "cascade"
        result: dict[str, object]
        if params["name"] == "get_inbox":
            assert args["after_id"] == 0
            result = {"messages": self.items if self.pending else []}
        else:
            assert params["name"] == "ack_inbox"
            assert args["inbox_ids"] == [1]
            self.ack_keys.append(args["native_key"])
            already = not self.pending
            self.pending = False
            if self.lose_ack:
                self.lose_ack = False
                raise httpx.ReadError("ACK committed before the response was lost")
            self.acked.set()
            result = {"acked": int(not already), "already_acked": already}
        return httpx.Response(200, json={"result": {"structuredContent": result}})

    async def send(self, text: str, key: str) -> None:
        assert text == "input"
        self.sent.append(key)


def _expected_key() -> str:
    return hashlib.sha256(
        "\0".join(("antigravity", "cascade", "a" * 32, "c" * 64)).encode()
    ).hexdigest()[:32]


async def test_attached_sender_sends_directly_with_a_deterministic_key_and_acks(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", home.send)
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(sender.run())
            _ = await asyncio.wait_for(home.acked.wait(), 2)
            _ = task.cancel()
    assert home.sent == [_expected_key()]
    assert home.ack_keys == [_expected_key()]
    assert not home.pending


async def test_attached_sender_resends_pending_item_with_the_same_key_after_failure(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    attempts: list[str] = []

    async def send(text: str, key: str) -> None:
        assert text == "input"
        attempts.append(key)
        if len(attempts) == 1:
            raise AgyPreSubmitError("App response lost after submission")

    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", send)
        with pytest.raises(AgyPreSubmitError):
            await sender.sweep()
        assert home.pending and home.ack_keys == []
        await sender.sweep()
    assert attempts == [_expected_key(), _expected_key()]
    assert home.ack_keys == [_expected_key()]


async def test_attached_sender_does_not_resend_after_a_lost_ack_response(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    home.lose_ack = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", home.send)
        with pytest.raises(httpx.ReadError):
            await sender.sweep()
        assert not home.pending
        await sender.sweep()
    assert home.sent == [_expected_key()]
    assert home.ack_keys == [_expected_key()]
