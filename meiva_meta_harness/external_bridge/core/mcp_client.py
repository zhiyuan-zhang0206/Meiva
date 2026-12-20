from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field

import httpx
from pydantic import BaseModel, ValidationError

from base.api_contracts.host.peer_capability import AgentStatusRow, GetStatusQuery
from base.api_contracts.host.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxMessageRow,
    InboxPageResult,
    RegisterAgentQuery,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.external_mcp.client_inbox import PAIRING_HEADER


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


def _decode_object(data: bytes | str, context: str) -> dict[str, object]:
    try:
        decoded = object_of(json.loads, data)
    except (ValueError, RecursionError) as error:
        raise McpRpcError(f"{context}: malformed JSON") from error
    return _as_dict(decoded, context)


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
        envelope = _decode_object(resp.content, f"MCP {method}")
        if "error" in envelope:
            err = _as_dict(envelope["error"], f"MCP {method} error")
            raise McpRpcError(f"MCP {method} failed ({err.get('code')}): {err.get('message')}")
        result = _as_dict(envelope.get("result"), f"MCP {method} result")
        sid = object_of(resp.headers.get, "mcp-session-id")
        if isinstance(sid, str) and sid:
            self.session_id = sid
        return result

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
        return _as_dict(result.get("structuredContent"), f"tool {name} structuredContent")

    async def _typed_tool[T: BaseModel](
        self,
        name: str,
        arguments: Mapping[str, object],
        query_model: type[BaseModel],
        result_model: type[T],
        *,
        as_self: bool = False,
    ) -> T:
        if as_self:
            if not self.agent_uuid:
                raise McpRpcError("Supply a provisioned agent UUID before calling a tool as it")
            arguments = {**arguments, "caller": self.agent_uuid}
        try:
            query = query_model.model_validate(arguments)
        except ValidationError as exc:
            raise McpRpcError(f"Tool {name} arguments do not match their contract: {exc}") from exc
        result = await self.call_tool(name, query.model_dump(mode="json", exclude_unset=True))
        try:
            return result_model.model_validate_json(json.dumps(result))
        except ValidationError as exc:
            raise McpRpcError(f"Tool {name} result does not match its contract: {exc}") from exc

    async def register_agent(self, label: str) -> RegisterAgentResult:
        return await self._typed_tool(
            "register_agent", {"label": label}, RegisterAgentQuery, RegisterAgentResult
        )

    async def set_label(self, label: str) -> SetLabelResult:
        return await self._typed_tool(
            "set_label", {"label": label}, SetLabelQuery, SetLabelResult, as_self=True
        )

    async def get_status(self, agent: int | str) -> AgentStatusRow:
        return await self._typed_tool(
            "get_status", {"agent": agent}, GetStatusQuery, AgentStatusRow
        )

    async def get_inbox(
        self,
        *,
        unread_only: bool = True,
        after_id: int = 0,
        limit: int = 50,
    ) -> list[InboxMessageRow]:
        res = await self._typed_tool(
            "get_inbox",
            {
                "unread_only": unread_only,
                "after_id": after_id,
                "limit": limit,
                **self._binding_args(),
            },
            GetInboxQuery,
            InboxPageResult,
            as_self=True,
        )
        return res.messages

    async def ack_inbox(self, inbox_ids: Sequence[int]) -> int:
        res = await self._typed_tool(
            "ack_inbox", {"inbox_ids": list(inbox_ids)}, AckInboxQuery, InboxAckResult, as_self=True
        )
        return res.acked

    async def ack_client_inbox(self, inbox_id: int, *, native_key: str | None = None) -> None:
        binding = self._binding_args()
        if not binding:
            raise McpRpcError("Client inbox ACK requires a binding")
        result = await self._typed_tool(
            "ack_inbox",
            {
                "inbox_ids": [inbox_id],
                **binding,
                **({"native_key": native_key} if native_key is not None else {}),
            },
            AckInboxQuery,
            InboxAckResult,
            as_self=True,
        )
        if result.acked == 1 or (result.acked == 0 and result.already_acked is True):
            return
        raise McpRpcError("The home did not confirm ACK for this client inbox item")

    async def display_to_user(
        self,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
        native_key: str | None = None,
    ) -> DisplayToUserResult:
        args: dict[str, object] = {"content": content, **self._binding_args()}
        if native_key is not None:
            args["native_key"] = native_key
        if suggestions is not None:
            args["suggestions"] = list(suggestions)
        if inbox_id is not None:
            args["inbox_id"] = inbox_id
        if operation_key is not None:
            args["operation_key"] = operation_key
        return await self._typed_tool(
            "display_to_user", args, DisplayToUserQuery, DisplayToUserResult, as_self=True
        )

    async def ask(
        self,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
    ) -> AskQuestionsResult:
        args: dict[str, object] = {
            "questions": [dict(q) for q in questions],
        }
        if operation_key is not None:
            args["operation_key"] = operation_key
        return await self._typed_tool("ask", args, AskQuery, AskQuestionsResult, as_self=True)

    async def set_steps(
        self, steps: Sequence[Mapping[str, object]], *, goal: str | None = None
    ) -> StepsResult:
        args: dict[str, object] = {"steps": [dict(s) for s in steps]}
        if goal is not None:
            args["goal"] = goal
        return await self._typed_tool("set_steps", args, SetStepsQuery, StepsResult, as_self=True)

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
