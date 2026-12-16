from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from services.external_bridge.core import McpRpcError, McpStreamableClient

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
        client_hdr_seen.append(_opt_hdr(request, "x-meiva-client-name"))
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
                        "structuredContent": {"steps": arg_dict["steps"], "max_visible_items": 6},
                        "isError": False,
                    },
                },
            )
        if tool_name == "report_work_steps":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "{}"}],
                        "structuredContent": {"ok": True, "upserted": 1},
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
            client_name="agy-bridge",
        )
        init_res = await client.initialize()
        assert init_res["protocolVersion"] == "2025-03-26"
        inbox = await client.get_inbox(limit=5)
        assert inbox == [{"id": 7, "content": "ping"}]
        report = await client.report_work_steps(
            [{"item_id": "s1", "kind": "agent_reasoning", "payload": "thinking"}],
            turn_key="conv:abc:turn:1",
        )
        assert report == {"ok": True, "upserted": 1}
        steps_res = await client.set_steps([{"title": "Phase 1", "status": "in_progress"}])
        assert steps_res == {
            "steps": [{"title": "Phase 1", "status": "in_progress"}],
            "max_visible_items": 6,
        }
        with pytest.raises(McpRpcError, match="unknown agent"):
            _ = await client.ack_inbox([7])

    assert session_hdr_seen[0] is None
    assert session_hdr_seen[1:] == ["mcp-sess-1", "mcp-sess-1", "mcp-sess-1", "mcp-sess-1"]
    assert client_hdr_seen == ["agy-bridge", "agy-bridge", "agy-bridge", "agy-bridge", "agy-bridge"]
    assert [name for name, _args in calls] == [
        "initialize",
        "get_inbox",
        "report_work_steps",
        "set_steps",
        "ack_inbox",
    ]


async def test_mcp_client_claim_identity_sets_client_header_and_omits_agent_alias() -> None:
    calls: list[tuple[str, dict[str, object], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        rpc_id = body["id"]
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        raw_args = params.get("arguments")
        args = dict(raw_args) if is_object_dict(raw_args) else {}
        calls.append((tool_name, args, _opt_hdr(request, "x-meiva-client-name")))
        if tool_name == "claim_identity":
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
        _ = await client.claim_identity("bridge-alpha", label="Worker Alpha")
        _ = await client.set_label("Worker Updated")
        _ = await client.display_to_user("Done", inbox_id=5)
        _ = await client.ask([{"title": "Proceed?"}], title="Confirm", description="Check")

    assert client.client_name == "bridge-alpha"
    assert [name for name, _args, _hdr in calls] == [
        "claim_identity",
        "set_label",
        "display_to_user",
        "ask",
    ]
    for name, args, hdr in calls:
        assert hdr == "bridge-alpha"
        assert "agent_alias" not in args
        if name == "claim_identity":
            assert args == {
                "client_name": "bridge-alpha",
                "label": "Worker Alpha",
                "harness": "external_mcp",
            }


async def test_mcp_client_sse_tracks_last_event_id_on_reconnect() -> None:
    seen_last_ids: list[str | None] = []
    seen_client_names: list[str | None] = []
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        assert request.method == "GET"
        seen_last_ids.append(_opt_hdr(request, "last-event-id"))
        seen_client_names.append(_opt_hdr(request, "x-meiva-client-name"))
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
            client_name="agy-sse",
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
    assert seen_client_names == ["agy-sse", "agy-sse"]
