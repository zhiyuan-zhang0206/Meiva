from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from functools import partial
from typing import Final, Protocol

from pydantic import BaseModel, ValidationError

from base.api_contracts.host.capabilities.agent.caller_identity import CALLER_IDENTITY_RECOVERY
from base.api_contracts.host.capabilities.agent.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    canonical_agent_uuid,
)
from base.host.boundary.json_values import is_object_dict

from ._tool_schemas import IDENTITY_INSTRUCTIONS, LOCAL_BRIDGE_INSTRUCTIONS, MCP_EVENTS
from ._validation import McpArgs, McpEventParams
from .principals import CloudMcpPrincipal, LocalMcpPrincipal, SurfacePrincipal, Wakeability
from .webhook_target import validate_webhook_url
from .webhooks import CallbackEndpointError, EventHub, safe_url_host

_log = logging.getLogger(__name__)
_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_SUPPORTED_PROTOCOL_VERSIONS: Final[tuple[str, ...]] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
)


class ClusterMcpBackend(Protocol):
    async def caller_exists(self, agent_uuid: str) -> bool: ...

    async def has_mcp_inbox(self, agent_uuid: str) -> bool: ...

    async def record_contact(self, agent_uuid: str) -> None: ...

    async def create_subscription(
        self,
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        *,
        client_id: str,
        subscription_id: str | None = None,
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> dict[str, object]: ...

    async def delete_subscription(self, subscription_id: str) -> bool: ...


def _rpc_error(
    rpc_id: object, code: int, message: str, *, data: Mapping[str, object] | None = None
) -> dict[str, object]:
    err: dict[str, object] = {"code": code, "message": message}
    if data is not None:
        err["data"] = dict(data)
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _rpc_ok(rpc_id: object, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _describe_server(
    method: str, params: Mapping[str, object], *, local: bool, local_tools: McpToolSource | None
) -> dict[str, object]:
    instructions = LOCAL_BRIDGE_INSTRUCTIONS if local else IDENTITY_INSTRUCTIONS
    if local and local_tools is not None and local_tools.instructions:
        instructions += "\n\n" + local_tools.instructions
    capabilities: dict[str, object] = {"tools": {"listChanged": False}}
    if not local:
        capabilities["events"] = {}
    if method == "server/discover":
        return {
            "resultType": "complete",
            "supportedVersions": ["2026-07-28"],
            "instructions": instructions,
            "capabilities": {**capabilities, "tools": {}},
        }
    requested = params.get("protocolVersion")
    version = requested if requested in _SUPPORTED_PROTOCOL_VERSIONS else _PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "instructions": instructions,
        "serverInfo": {
            "name": "meiva-local-bridge" if local else "meiva-agent-network",
            "version": "1.0.0",
        },
        "capabilities": capabilities,
    }


@dataclass(frozen=True, slots=True)
class _CallerContext:
    surface_principal: SurfacePrincipal
    caller_header: str | None


@dataclass(frozen=True, slots=True)
class McpToolContext:
    principal: str | None
    require_caller: Callable[[str], Awaitable[str]]
    local: bool = False
    cloud_principal: CloudMcpPrincipal | None = None


def _json_reply(data: dict[str, object]) -> dict[str, object]:
    return {
        "content": [{"type": "text", "text": json.dumps(data, sort_keys=True)}],
        "structuredContent": data,
        "isError": False,
    }


@dataclass(frozen=True, slots=True)
class McpTool:
    name: str
    descriptor: dict[str, object]
    call: Callable[[object, McpToolContext], Awaitable[dict[str, object]]]
    # Turns what `call` returned into the `tools/call` result.
    reply: Callable[[dict[str, object]], dict[str, object]] = _json_reply

    @classmethod
    def bind[Input: BaseModel, Output: BaseModel](
        cls,
        name: str,
        description: str,
        query: type[Input],
        result: type[Output],
        handler: Callable[[Input, McpToolContext], Awaitable[Output]],
    ) -> McpTool:
        async def call(args: object, context: McpToolContext) -> dict[str, object]:
            if not is_object_dict(args):
                raise ValueError("tools/call arguments must be an object")
            try:
                validated = query.model_validate(args)
            except ValidationError as exc:
                caller = query.model_fields.get("caller")
                if caller is not None and caller.is_required() and "caller" not in args:
                    raise ValueError(f"caller is required. {CALLER_IDENTITY_RECOVERY}") from exc
                raise
            page = await handler(validated, context)
            return page.model_dump(mode="json")

        return cls(
            name,
            {
                "name": name,
                "description": description,
                "inputSchema": query.model_json_schema(),
                "outputSchema": result.model_json_schema(mode="serialization"),
            },
            call,
        )


class McpToolSource(Protocol):
    """Tools another process publishes, so the surface asks for them when a client does."""

    @property
    def instructions(self) -> str: ...

    async def descriptors(self) -> Sequence[dict[str, object]]: ...

    def find(self, name: str) -> McpTool | None:
        """The tool of this name, without asking the other process what it publishes."""
        ...


@dataclass(slots=True)
class McpService:
    backend: ClusterMcpBackend
    tools: tuple[McpTool, ...] = field(kw_only=True)
    _bound_tools: dict[str, McpTool] = field(init=False, repr=False)
    # Served to a `LocalMcpPrincipal` only, whichever instance holds them.
    local_tools: McpToolSource | None = None
    hub: EventHub | None = None
    allow_loopback_webhooks: bool = False
    allow_fake_ip_webhooks: bool = False
    resolve_host: Callable[[str], Sequence[str]] | None = None

    require_claimed: Callable[[str], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        self._bound_tools = {}
        for tool in self.tools:
            if tool.name in self._bound_tools:
                raise ValueError(f"Duplicate MCP tool: {tool.name}")
            self._bound_tools[tool.name] = tool

    async def _verify_caller(self, caller: str, *, ctx: _CallerContext) -> str:
        if not caller.strip():
            raise ValueError(f"caller is required. {CALLER_IDENTITY_RECOVERY}")
        if ctx.caller_header is not None and ctx.caller_header.strip() != caller:
            raise ValueError(
                f"X-Meiva-Agent-UUID disagrees with caller. {CALLER_IDENTITY_RECOVERY}"
            )
        if ctx.surface_principal.agent_uuid not in {None, caller}:
            raise ValueError("Caller disagrees with the provisioned MCP Agent")
        if not await self.backend.caller_exists(caller):
            raise ValueError(f"Unknown caller UUID {caller!r}. {CALLER_IDENTITY_RECOVERY}")
        if isinstance(ctx.surface_principal, LocalMcpPrincipal):
            if self.require_claimed is None:
                raise PermissionError("This surface has no claimed sessions")
            await self.require_claimed(caller)
        else:
            await self.backend.record_contact(caller)
        return caller

    async def handle_jsonrpc(
        self,
        payload: Mapping[str, object],
        *,
        surface_principal: SurfacePrincipal,
        caller_header: str | None = None,
    ) -> dict[str, object] | None:
        ctx = _CallerContext(
            caller_header=caller_header,
            surface_principal=surface_principal,
        )
        method = payload.get("method")
        rpc_id = payload.get("id")
        raw_params = payload.get("params")
        params: Mapping[str, object] = raw_params if is_object_dict(raw_params) else {}
        is_call = "id" in payload
        # Checked before anything runs: a reply cannot carry an infinite number, for example.
        if is_call and (isinstance(rpc_id, bool) or not isinstance(rpc_id, str | int)):
            return _rpc_error(None, -32600, "JSON-RPC request id must be a string or an integer")
        if not isinstance(method, str):
            return _rpc_error(rpc_id, -32600, "Invalid JSON-RPC request method")
        if not is_call:
            return None

        local = isinstance(surface_principal, LocalMcpPrincipal)
        if method in {"initialize", "server/discover"}:
            return _rpc_ok(
                rpc_id, _describe_server(method, params, local=local, local_tools=self.local_tools)
            )
        if method == "ping":
            return _rpc_ok(rpc_id, {})
        if method == "tools/list":
            return _rpc_ok(rpc_id, {"tools": await self._descriptors(local=local)})
        if method == "tools/call":
            return await self._handle_tool_call(rpc_id, params, ctx)
        if not local and method in {"events/list", "events/subscribe", "events/unsubscribe"}:
            return await self._handle_events(rpc_id, method, params, ctx)
        return _rpc_error(rpc_id, -32601, f"Unknown MCP method: {method}")

    async def _descriptors(self, *, local: bool) -> list[dict[str, object]]:
        bound = [tool.descriptor for tool in self._bound_tools.values()]
        if not local or self.local_tools is None:
            return bound
        return [*bound, *await self.local_tools.descriptors()]

    def _tool(self, name: str, *, local: bool) -> McpTool:
        tool = self._bound_tools.get(name)
        if tool is None and local and self.local_tools is not None:
            tool = self.local_tools.find(name)
        if tool is None:
            raise ValueError(f"Unknown tool: {name}")
        return tool

    def _tool_context(self, ctx: _CallerContext) -> McpToolContext:
        cloud = (
            ctx.surface_principal if isinstance(ctx.surface_principal, CloudMcpPrincipal) else None
        )
        return McpToolContext(
            principal=ctx.surface_principal.client_id,
            require_caller=partial(self._verify_caller, ctx=ctx),
            local=isinstance(ctx.surface_principal, LocalMcpPrincipal),
            cloud_principal=cloud,
        )

    async def _handle_tool_call(
        self, rpc_id: object, params: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object]:
        name = params.get("name")
        if not isinstance(name, str):
            return _rpc_error(rpc_id, -32602, "tools/call requires string tool name")
        try:
            context = self._tool_context(ctx)
            tool = self._tool(name, local=context.local)
            data = await tool.call(params.get("arguments", {}), context)
        except (
            TypeError,
            ValueError,
            KeyError,
            LookupError,
            RuntimeError,
            PermissionError,
            ConnectionError,
        ) as exc:
            if name == "spawn_agent":
                _log.warning("MCP spawn refused: %s", exc)
            return _rpc_ok(
                rpc_id,
                {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            )
        return _rpc_ok(rpc_id, tool.reply(data))

    async def _resolve_event_target_uuid(self, ctx: _CallerContext, raw_args: object) -> str:
        target = McpEventParams.parse_arguments(raw_args)
        if target is None:
            raise ValueError(
                "Provide the agent UUID as arguments.agent_uuid. " + CALLER_IDENTITY_RECOVERY
            )
        if ctx.caller_header is not None and canonical_agent_uuid(ctx.caller_header) != target:
            raise ValueError("X-Meiva-Agent-UUID disagrees with arguments.agent_uuid")
        if ctx.surface_principal.agent_uuid not in {None, target}:
            raise ValueError("Subscription target disagrees with the provisioned MCP Agent")
        if not await self.backend.has_mcp_inbox(target):
            raise ValueError(f"Unknown agent UUID {target!r}. {CALLER_IDENTITY_RECOVERY}")
        await self.backend.record_contact(target)
        return target

    async def _subscribe_event(
        self, ctx: _CallerContext, params: Mapping[str, object]
    ) -> dict[str, object]:
        principal = ctx.surface_principal
        if (
            not isinstance(principal, CloudMcpPrincipal)
            or principal.agent_uuid is None
            or principal.wakeability is not Wakeability.WAKEABLE
        ):
            raise ValueError(
                "Webhook subscriptions require a wakeable OAuth client with a provisioned Agent"
            )
        name = McpArgs.req_str(params, "name")
        if name != INBOX_MESSAGE_RECEIVED_EVENT_NAME:
            raise ValueError(f"Unsupported event name: {name!r}")
        target_uuid = await self._resolve_event_target_uuid(ctx, params.get("arguments"))
        raw_url, secret = McpEventParams.parse_delivery(params.get("delivery"), require_secret=True)
        if secret is None:
            raise ValueError("delivery.secret is required")
        validated_url = await asyncio.to_thread(
            validate_webhook_url,
            raw_url,
            allow_loopback=self.allow_loopback_webhooks,
            allow_fake_ip=self.allow_fake_ip_webhooks,
            resolve_host=self.resolve_host,
        )
        if self.hub is None:
            raise RuntimeError("EventHub is not configured on McpService")
        now = self.hub.clock().astimezone(UTC)
        expires_at = McpEventParams.parse_ttl(params, now)
        prev_secret_until = (now + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        principal_key = ctx.surface_principal.client_id
        sub_id = McpEventParams.subscription_id(
            principal_key, validated_url, name, {"agent_uuid": target_uuid}
        )
        await self.hub.verify_webhook_endpoint(
            principal=principal_key,
            url=validated_url,
            secret=secret,
            subscription_id=sub_id,
            resolve_host=self.resolve_host,
        )
        _ = await self.backend.create_subscription(
            target_uuid,
            (INBOX_MESSAGE_RECEIVED_EVENT_NAME,),
            "webhook",
            validated_url,
            secret,
            subscription_id=sub_id,
            client_id=principal.client_id,
            expires_at=expires_at,
            prev_secret_until=prev_secret_until,
        )
        _log.warning(
            "MCP events/subscribe ok sub_id=%s agent_uuid=%s host=%s",
            sub_id,
            target_uuid,
            safe_url_host(validated_url),
        )
        return {
            "id": sub_id,
            "refreshBefore": expires_at,
            "cursor": None,
            "truncated": False,
        }

    async def _unsubscribe_event(
        self, ctx: _CallerContext, params: Mapping[str, object]
    ) -> dict[str, object]:
        name = McpArgs.req_str(params, "name")
        if name != INBOX_MESSAGE_RECEIVED_EVENT_NAME:
            raise ValueError(f"Unsupported event name: {name!r}")
        target_uuid = await self._resolve_event_target_uuid(ctx, params.get("arguments"))
        # Nothing is sent, so the host is not resolved: it may be gone, which is why this is called.
        url, _ = McpEventParams.parse_delivery(params.get("delivery"), require_secret=False)
        sub_id = McpEventParams.subscription_id(
            ctx.surface_principal.client_id, url, name, {"agent_uuid": target_uuid}
        )
        _ = await self.backend.delete_subscription(sub_id)
        _log.warning(
            "MCP events/unsubscribe ok sub_id=%s agent_uuid=%s host=%s",
            sub_id,
            target_uuid,
            safe_url_host(url),
        )
        return {}

    async def _handle_events(
        self, rpc_id: object, method: str, params: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object]:
        if method == "events/list":
            _log.warning("MCP events/list")
            return _rpc_ok(rpc_id, {"events": list(MCP_EVENTS)})
        raw_delivery = params.get("delivery")
        host = (
            safe_url_host(raw_delivery.get("url")) if is_object_dict(raw_delivery) else "<unknown>"
        )
        _log.warning("MCP %s start host=%s", method, host)
        try:
            if method == "events/subscribe":
                return _rpc_ok(rpc_id, await self._subscribe_event(ctx, params))
            return _rpc_ok(rpc_id, await self._unsubscribe_event(ctx, params))
        except CallbackEndpointError as exc:
            _log.warning(
                "MCP %s callback failed host=%s reason=%s",
                method,
                host,
                exc.reason,
            )
            return _rpc_error(
                rpc_id, -32015, f"CallbackEndpointError: {exc}", data={"reason": exc.reason}
            )
        except (TypeError, ValueError, KeyError, LookupError) as exc:
            _log.warning(
                "MCP %s rejected host=%s error_type=%s message=%s",
                method,
                host,
                type(exc).__name__,
                exc,
            )
            return _rpc_error(rpc_id, -32602, str(exc))
