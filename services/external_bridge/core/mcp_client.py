from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.agent_runner.external_mcp.client_inbox import PAIRING_HEADER


class McpRpcError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class McpSseEvent:
    id: int | None
    event: str
    data: dict[str, object]


def _default_id_counter() -> Callable[[], int]:
    state = [0]

    def next_id() -> int:
        state[0] += 1
        return state[0]

    return next_id


def _as_dict(value: object, context: str) -> dict[str, object]:
    if not is_object_dict(value):
        raise McpRpcError(f"{context}: expected JSON object")
    return dict(value)


def _as_list(value: object, context: str) -> list[dict[str, object]]:
    if not is_object_list(value):
        raise McpRpcError(f"{context}: expected JSON array")
    return [_as_dict(item, context) for item in value]


def _parse_sse_data(
    data_parts: Sequence[str], event_id: int | None, event_name: str
) -> McpSseEvent | None:
    if not data_parts:
        return None
    try:
        parsed = object_of(json.loads, "\n".join(data_parts))
    except json.JSONDecodeError:
        return None
    if not is_object_dict(parsed):
        return None
    return McpSseEvent(id=event_id, event=event_name, data=dict(parsed))


def _parse_sse_frame(lines: Sequence[str]) -> McpSseEvent | None:
    event_id: int | None = None
    event_name = "message"
    data_parts: list[str] = []
    for raw in lines:
        if not raw or raw.startswith(":"):
            continue
        field_name, sep, value = raw.partition(":")
        val = value[1:] if sep and value.startswith(" ") else value
        if field_name == "id" and val.isdigit():
            event_id = int(val)
        elif field_name == "event" and val:
            event_name = val
        elif field_name == "data":
            data_parts.append(val)
    return _parse_sse_data(data_parts, event_id, event_name)


async def _read_sse_events(resp: httpx.Response, *, paired: bool) -> AsyncGenerator[McpSseEvent]:
    frame: list[str] = []
    async for line in resp.aiter_lines():
        if line == "":
            if frame:
                parsed = _parse_sse_frame(frame)
                if (
                    parsed is None
                    and paired
                    and frame
                    in (
                        [": keepalive"],
                        [": subscribed"],
                    )
                ):
                    parsed = McpSseEvent(id=None, event="keepalive", data={})
                frame.clear()
                if parsed is not None:
                    yield parsed
        else:
            frame.append(line)
    if frame and not paired:
        parsed = _parse_sse_frame(frame)
        if parsed is not None:
            yield parsed


@dataclass(slots=True)
class McpStreamableClient:
    mcp_url: str
    token_provider: Callable[[], str]
    http_client: httpx.AsyncClient
    timeout_s: float = 15.0
    next_rpc_id: Callable[[], int] = field(default_factory=_default_id_counter)
    session_id: str | None = None
    agent_uuid: str | None = None
    binding_id: str | None = None
    cascade_id: str | None = None
    client_pairing: str | None = field(default=None, repr=False)

    def _binding_args(self) -> dict[str, object]:
        if self.binding_id is None:
            return {}
        if not self.cascade_id or not self.client_pairing:
            raise McpRpcError("Client inbox requires a Cascade and pairing")
        return {"binding_id": self.binding_id, "cascade_id": self.cascade_id}

    def _headers(self, *, accept: str = "application/json") -> dict[str, str]:
        token = self.token_provider().strip()
        if not token:
            raise McpRpcError("Bearer token is empty")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": accept,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.agent_uuid and self.agent_uuid.strip():
            headers["X-Meiva-Agent-UUID"] = self.agent_uuid.strip()
        if self.client_pairing:
            headers[PAIRING_HEADER] = self.client_pairing
        return headers

    async def rpc(
        self, method: str, params: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        body: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": self.next_rpc_id(),
            "method": method,
            "params": dict(params or {}),
        }
        resp = await self.http_client.post(
            self.mcp_url,
            json=body,
            headers=self._headers(),
            timeout=self.timeout_s,
        )
        if resp.status_code >= 400:
            raise McpRpcError(f"MCP {method} HTTP {resp.status_code}: {resp.text}")
        sid = object_of(resp.headers.get, "mcp-session-id")
        if isinstance(sid, str) and sid:
            self.session_id = sid
        envelope = _as_dict(object_of(resp.json), f"MCP {method}")
        if "error" in envelope:
            err = _as_dict(envelope["error"], f"MCP {method} error")
            raise McpRpcError(f"MCP {method} failed ({err.get('code')}): {err.get('message')}")
        return _as_dict(envelope.get("result"), f"MCP {method} result")

    async def initialize(self) -> dict[str, object]:
        return await self.rpc("initialize")

    async def close_session(self) -> None:
        if not self.session_id:
            return
        resp = await self.http_client.delete(
            self.mcp_url,
            headers=self._headers(),
            timeout=self.timeout_s,
        )
        if resp.status_code >= 400:
            raise McpRpcError(f"MCP close_session HTTP {resp.status_code}: {resp.text}")
        self.session_id = None

    async def call_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        result = await self.rpc("tools/call", {"name": name, "arguments": dict(arguments)})
        if result.get("isError") is True:
            content = result.get("content")
            msg = name
            if is_object_list(content) and content:
                first = content[0]
                if is_object_dict(first) and isinstance(first.get("text"), str):
                    msg = str(first["text"])
            raise McpRpcError(f"Tool {name} failed: {msg}")
        structured = result.get("structuredContent")
        if is_object_dict(structured):
            return dict(structured)
        content = result.get("content")
        if is_object_list(content) and content:
            first = content[0]
            if is_object_dict(first):
                raw_text = first.get("text")
                if isinstance(raw_text, str):
                    return _as_dict(object_of(json.loads, raw_text), f"tool {name}")
        return {}

    async def _call_as_self(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        if not self.agent_uuid:
            raise McpRpcError(
                "Register an agent or supply its existing UUID before calling a tool as it"
            )
        return await self.call_tool(name, {**arguments, "caller": self.agent_uuid})

    async def register_agent(self, label: str) -> dict[str, object]:
        return await self.call_tool("register_agent", {"label": label})

    async def set_label(self, label: str) -> dict[str, object]:
        return await self._call_as_self("set_label", {"label": label})

    async def get_status(self, agent: int | str) -> dict[str, object]:
        return await self.call_tool("get_status", {"agent": agent})

    async def get_inbox(
        self,
        *,
        unread_only: bool = True,
        after_id: int = 0,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        res = await self._call_as_self(
            "get_inbox",
            {
                "unread_only": unread_only,
                "after_id": after_id,
                "limit": limit,
                **self._binding_args(),
            },
        )
        return _as_list(res.get("messages", []), "get_inbox.messages")

    async def ack_inbox(self, inbox_ids: Sequence[int]) -> int:
        res = await self._call_as_self("ack_inbox", {"inbox_ids": list(inbox_ids)})
        acked = res.get("acked", 0)
        return acked if isinstance(acked, int) and not isinstance(acked, bool) else 0

    async def ack_client_inbox(self, inbox_id: int) -> None:
        binding = self._binding_args()
        if not binding:
            raise McpRpcError("Client inbox ACK requires a binding")
        result = await self._call_as_self("ack_inbox", {"inbox_ids": [inbox_id], **binding})
        acked = result.get("acked")
        if type(acked) is int and (
            acked == 1 or (acked == 0 and result.get("already_acked") is True)
        ):
            return
        raise McpRpcError("The home did not confirm ACK for this client inbox item")

    async def display_to_user(
        self,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        args: dict[str, object] = {"content": content}
        if suggestions is not None:
            args["suggestions"] = list(suggestions)
        if inbox_id is not None:
            args["inbox_id"] = inbox_id
        if operation_key is not None:
            args["operation_key"] = operation_key
        return await self._call_as_self("display_to_user", args)

    async def ask(
        self,
        questions: Sequence[Mapping[str, object]],
        *,
        title: str | None = None,
        description: str | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        args: dict[str, object] = {
            "questions": [dict(q) for q in questions],
        }
        if title is not None:
            args["title"] = title
        if description is not None:
            args["description"] = description
        if operation_key is not None:
            args["operation_key"] = operation_key
        return await self._call_as_self("ask", args)

    async def set_steps(self, steps: Sequence[Mapping[str, object]]) -> dict[str, object]:
        return await self._call_as_self("set_steps", {"steps": [dict(s) for s in steps]})

    async def report_work_steps(
        self,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]:
        args: dict[str, object] = {
            "steps": [dict(s) for s in steps],
        }
        if turn_key is not None:
            args["turn_key"] = turn_key
        if inbox_id is not None:
            args["inbox_id"] = inbox_id
        if display_id is not None:
            args["display_id"] = display_id
        return await self._call_as_self("report_work_steps", args)

    async def report_runtime_state(
        self,
        *,
        status: str | None = None,
        subagents: Sequence[Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        args: dict[str, object] = {}
        if status is not None:
            args["status"] = status
        if subagents is not None:
            args["subagents"] = [dict(s) for s in subagents]
        return await self._call_as_self("report_runtime_state", args)

    async def iter_sse_events(
        self,
        agent_uuid: str,
        *,
        last_event_id: int = 0,
        once: bool = False,
    ) -> AsyncGenerator[McpSseEvent]:
        headers = self._headers(accept="text/event-stream")
        if last_event_id > 0:
            headers["Last-Event-ID"] = str(last_event_id)
        params: dict[str, str] = {"agent_uuid": agent_uuid}
        if self.binding_id is not None:
            params["binding_id"] = self.binding_id
        if once:
            params["once"] = "1"
        async with self.http_client.stream(
            "GET",
            self.mcp_url,
            params=params,
            headers=headers,
            timeout=None if self.binding_id is None else 35.0,
        ) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                raise McpRpcError(
                    f"MCP SSE stream HTTP {resp.status_code}: {body.decode('utf-8', errors='replace')}"
                )
            async for event in _read_sse_events(resp, paired=self.binding_id is not None):
                yield event
