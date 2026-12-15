from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from base.host.boundary.json_values import is_object_dict, is_object_list

from .webhooks import validate_webhook_url

_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_SUPPORTED_EVENT_TYPES: Final[tuple[str, ...]] = ("inbox_message", "agent_reply", "agent_status")

_TOOLS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "claim_identity",
        "description": "Claim or refresh a stable cluster identity (alias >= 9000 + UUID) for this external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client_name": {"type": "string"},
                "label": {"type": "string"},
                "harness": {"type": "string"},
            },
            "required": ["client_name"],
        },
    },
    {
        "name": "get_inbox",
        "description": "Read messages delivered to an external agent's cluster inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_alias": {"type": "integer"},
                "unread_only": {"type": "boolean", "default": True},
                "after_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["agent_alias"],
        },
    },
    {
        "name": "ack_inbox",
        "description": "Acknowledge processed external inbox message IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_alias": {"type": "integer"},
                "inbox_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["agent_alias", "inbox_ids"],
        },
    },
    {
        "name": "post_reply",
        "description": "Publish a status or final reply back to the cluster from this external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_alias": {"type": "integer"},
                "content": {"type": "string"},
                "inbox_id": {"type": "integer"},
            },
            "required": ["agent_alias", "content"],
        },
    },
    {
        "name": "list_agents",
        "description": "List all cluster agents and registered external agents across hosts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_status",
        "description": "Read status of a cluster or external agent by numeric alias or UUID.",
        "inputSchema": {
            "type": "object",
            "properties": {"agent": {"type": ["integer", "string"]}},
            "required": ["agent"],
        },
    },
    {
        "name": "get_last_message",
        "description": "Read the latest reply/message from a cluster or external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {"agent": {"type": ["integer", "string"]}},
            "required": ["agent"],
        },
    },
    {
        "name": "send_message",
        "description": "Send a message to any cluster agent or external agent by alias or UUID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": ["integer", "string"]},
                "content": {"type": "string"},
                "from_alias": {"type": "integer"},
                "operation_key": {"type": "string"},
            },
            "required": ["to", "content"],
        },
    },
    {
        "name": "spawn_agent",
        "description": "Spawn a new worker agent across any configured harness (claude_code, codex, antigravity/gemini-4-hydrogen).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string"},
                "harness": {"type": "string"},
                "prompt": {"type": "string"},
                "label": {"type": "string"},
                "reasoning_effort": {"type": "string"},
                "machine": {"type": "string"},
                "display_to_user": {"type": "boolean", "default": False},
                "operation_key": {"type": "string"},
            },
            "required": ["model"],
        },
    },
    {
        "name": "interrupt_agent",
        "description": "Cancel the current running turn of a cluster agent.",
        "inputSchema": {
            "type": "object",
            "properties": {"agent": {"type": ["integer", "string"]}},
            "required": ["agent"],
        },
    },
)


class ClusterMcpBackend(Protocol):
    async def claim_identity(
        self, client_name: str, label: str | None, harness: str
    ) -> dict[str, object]: ...

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int: ...

    async def post_reply(
        self, agent_alias: int, content: str, inbox_id: int | None
    ) -> dict[str, object]: ...

    async def list_agents(self) -> list[dict[str, object]]: ...

    async def get_status(self, target: int | str) -> dict[str, object]: ...

    async def get_last_message(self, target: int | str) -> dict[str, object]: ...

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_alias: int | None,
        operation_key: str | None,
    ) -> dict[str, object]: ...

    async def spawn_agent(self, params: Mapping[str, object]) -> dict[str, object]: ...

    async def interrupt_agent(self, target: int | str) -> dict[str, object]: ...

    async def create_subscription(
        self,
        agent_alias: int,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
    ) -> dict[str, object]: ...

    async def list_subscriptions(self, agent_alias: int | None) -> list[dict[str, object]]: ...

    async def delete_subscription(self, subscription_id: str) -> bool: ...

    async def poll_events(
        self, agent_alias: int | None, *, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...


def _str_arg(args: Mapping[str, object], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected non-empty string for {key!r}")
    return value


def _opt_str_arg(args: Mapping[str, object], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Expected string for {key!r}")
    return value


def _int_arg(args: Mapping[str, object], key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"Expected integer for {key!r}")
    return value


def _opt_int_arg(args: Mapping[str, object], key: str) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"Expected integer for {key!r}")
    return value


def _target_arg(args: Mapping[str, object], key: str) -> int | str:
    value = args.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValueError(f"Expected integer alias or UUID string for {key!r}")


def _rpc_error(rpc_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _rpc_ok(rpc_id: object, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


@dataclass(slots=True)
class McpService:
    backend: ClusterMcpBackend
    allow_loopback_webhooks: bool = False
    resolve_host: Callable[[str], Sequence[str]] | None = None

    async def handle_jsonrpc(self, payload: Mapping[str, object]) -> dict[str, object] | None:
        method = payload.get("method")
        rpc_id = payload.get("id")
        raw_params = payload.get("params")
        params: Mapping[str, object] = raw_params if is_object_dict(raw_params) else {}
        if not isinstance(method, str):
            return _rpc_error(rpc_id, -32600, "Invalid JSON-RPC request method")
        if rpc_id is None:
            return None

        if method == "initialize":
            return _rpc_ok(
                rpc_id,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "serverInfo": {"name": "meiva-agent-network", "version": "1.0.0"},
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "experimental": {
                            "io.modelcontextprotocol/events": {
                                "subscribe": True,
                                "poll": True,
                                "stream": True,
                            }
                        },
                    },
                },
            )
        if method == "ping":
            return _rpc_ok(rpc_id, {})
        if method == "tools/list":
            return _rpc_ok(rpc_id, {"tools": list(_TOOLS)})
        if method == "tools/call":
            return await self._handle_tool_call(rpc_id, params)
        if method in {"events/list", "events/subscribe", "events/unsubscribe", "events/poll"}:
            return await self._handle_events(rpc_id, method, params)
        return _rpc_error(rpc_id, -32601, f"Unknown MCP method: {method}")

    async def _handle_tool_call(
        self, rpc_id: object, params: Mapping[str, object]
    ) -> dict[str, object]:
        name = params.get("name")
        raw_args = params.get("arguments")
        args: Mapping[str, object] = raw_args if is_object_dict(raw_args) else {}
        if not isinstance(name, str):
            return _rpc_error(rpc_id, -32602, "tools/call requires string tool name")
        try:
            data = await self._dispatch_tool(name, args)
        except (TypeError, ValueError, KeyError, LookupError, RuntimeError, PermissionError) as exc:
            return _rpc_ok(
                rpc_id,
                {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            )
        return _rpc_ok(
            rpc_id,
            {
                "content": [{"type": "text", "text": json.dumps(data, sort_keys=True)}],
                "structuredContent": data,
                "isError": False,
            },
        )

    async def _dispatch_identity_tool(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "claim_identity":
            return await self.backend.claim_identity(
                _str_arg(args, "client_name"),
                _opt_str_arg(args, "label"),
                _opt_str_arg(args, "harness") or "external_mcp",
            )
        if name == "get_inbox":
            alias = _int_arg(args, "agent_alias")
            items = await self.backend.get_inbox(
                alias,
                unread_only=bool(args.get("unread_only", True)),
                after_id=_opt_int_arg(args, "after_id") or 0,
                limit=_opt_int_arg(args, "limit") or 50,
            )
            return {"agent_alias": alias, "messages": items}
        if name == "ack_inbox":
            alias = _int_arg(args, "agent_alias")
            raw_ids = args.get("inbox_ids")
            if not is_object_list(raw_ids):
                raise ValueError("ack_inbox requires integer list inbox_ids")
            ids: list[int] = []
            for item in raw_ids:
                if isinstance(item, bool) or not isinstance(item, int):
                    raise TypeError("inbox_ids entries must be integers")
                ids.append(item)
            return {"agent_alias": alias, "acked": await self.backend.ack_inbox(alias, ids)}
        if name == "post_reply":
            return await self.backend.post_reply(
                _int_arg(args, "agent_alias"),
                _str_arg(args, "content"),
                _opt_int_arg(args, "inbox_id"),
            )
        return None

    async def _dispatch_tool(self, name: str, args: Mapping[str, object]) -> dict[str, object]:
        identity_res = await self._dispatch_identity_tool(name, args)
        if identity_res is not None:
            return identity_res
        if name == "list_agents":
            return {"agents": await self.backend.list_agents()}
        if name == "get_status":
            return await self.backend.get_status(_target_arg(args, "agent"))
        if name == "get_last_message":
            return await self.backend.get_last_message(_target_arg(args, "agent"))
        if name == "send_message":
            return await self.backend.send_message(
                _target_arg(args, "to"),
                _str_arg(args, "content"),
                from_alias=_opt_int_arg(args, "from_alias"),
                operation_key=_opt_str_arg(args, "operation_key"),
            )
        if name == "spawn_agent":
            return await self.backend.spawn_agent(args)
        if name == "interrupt_agent":
            return await self.backend.interrupt_agent(_target_arg(args, "agent"))
        raise ValueError(f"Unknown tool: {name}")

    async def _subscribe_events(self, params: Mapping[str, object]) -> dict[str, object]:
        alias = _int_arg(params, "agent_alias")
        raw_types = params.get("event_types", list(_SUPPORTED_EVENT_TYPES))
        if not is_object_list(raw_types):
            raise TypeError("event_types must be an array of strings")
        event_types = tuple(item for item in raw_types if isinstance(item, str))
        mode = _opt_str_arg(params, "delivery_mode") or "sse"
        if mode not in {"sse", "webhook", "poll"}:
            raise ValueError("delivery_mode must be sse, webhook, or poll")
        raw_url = _opt_str_arg(params, "webhook_url")
        validated_url: str | None = None
        if mode == "webhook":
            if raw_url is None:
                raise ValueError("webhook delivery_mode requires webhook_url")
            validated_url = validate_webhook_url(
                raw_url,
                allow_loopback=self.allow_loopback_webhooks,
                resolve_host=self.resolve_host,
            )
        hmac_secret = _opt_str_arg(params, "hmac_secret")
        sub = await self.backend.create_subscription(
            alias, event_types, mode, validated_url, hmac_secret
        )
        return {"subscription": sub}

    async def _handle_events(
        self, rpc_id: object, method: str, params: Mapping[str, object]
    ) -> dict[str, object]:
        try:
            if method == "events/list":
                alias = _opt_int_arg(params, "agent_alias")
                return _rpc_ok(
                    rpc_id,
                    {
                        "event_types": list(_SUPPORTED_EVENT_TYPES),
                        "subscriptions": await self.backend.list_subscriptions(alias),
                    },
                )
            if method == "events/subscribe":
                return _rpc_ok(rpc_id, await self._subscribe_events(params))
            if method == "events/unsubscribe":
                sub_id = _str_arg(params, "subscription_id")
                removed = await self.backend.delete_subscription(sub_id)
                return _rpc_ok(rpc_id, {"deleted": removed})
            alias = _opt_int_arg(params, "agent_alias")
            after_id = _opt_int_arg(params, "after_id") or 0
            limit = _opt_int_arg(params, "limit") or 50
            events = await self.backend.poll_events(alias, after_id=after_id, limit=limit)
            return _rpc_ok(rpc_id, {"events": events})
        except (TypeError, ValueError, KeyError, LookupError) as exc:
            return _rpc_error(rpc_id, -32602, str(exc))
