from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

from pydantic import BaseModel

from base.host.boundary.json_values import is_object_dict, is_object_list

from ._tool_schemas import (
    CALLER_IDENTITY_RECOVERY,
    CALLER_TOOLS,
    IDENTITY_INSTRUCTIONS,
    MCP_EVENTS,
    TOOLS,
)
from ._validation import (
    MCP_INBOX_EVENT_NAME,
    McpArgs,
    McpEventParams,
    validate_ask_questions,
    validate_relative_memory_path,
    validate_set_steps,
)
from .client_inbox import ClientInbox, ClientScope
from .webhooks import CallbackEndpointError, EventHub, safe_url_host, validate_webhook_url

_log = logging.getLogger(__name__)
_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_SUPPORTED_PROTOCOL_VERSIONS: Final[tuple[str, ...]] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
)
_SCHEDULE_TRIGGERS: Final[frozenset[str]] = frozenset({"at", "cron", "every"})
_SCHEDULE_ACTIONS: Final[frozenset[str]] = frozenset({"enable", "disable", "cancel", "run_now"})
_SELF_SCOPED_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "set_label",
        "get_inbox",
        "ack_inbox",
        "report_runtime_state",
        "display_to_user",
        "ask",
        "close_question",
        "list_open_questions",
        "set_steps",
    }
)


class ClusterMcpBackend(Protocol):
    async def register_agent(self, label: str, /) -> dict[str, object]: ...

    async def caller_exists(self, agent_uuid: str) -> bool: ...

    async def has_mcp_inbox(self, agent_uuid: str) -> bool: ...

    async def set_label(
        self, agent_uuid: str, label: str, *, client: ClientScope | None = None
    ) -> dict[str, object]: ...

    async def get_inbox(
        self, agent_uuid: str, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...

    async def ack_inbox(self, agent_uuid: str, inbox_ids: Sequence[int]) -> int: ...

    async def display_to_user(
        self,
        agent_uuid: str,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    async def ask(
        self,
        agent_uuid: str,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
        client: ClientScope | None = None,
    ) -> dict[str, object]: ...

    async def close_question(
        self, agent_uuid: str, question_id: int, *, client: ClientScope | None = None
    ) -> dict[str, object]: ...

    async def list_open_questions(
        self, agent_uuid: str, *, client: ClientScope | None = None
    ) -> list[dict[str, object]]: ...

    async def set_steps(
        self,
        agent_uuid: str,
        steps: Sequence[Mapping[str, object]],
        *,
        client: ClientScope | None = None,
    ) -> dict[str, object]: ...

    async def get_status(self, target: int | str) -> dict[str, object]: ...

    async def get_last_message(self, target: int | str) -> dict[str, object]: ...

    async def send_message(
        self,
        to: int | str,
        content: str,
        *,
        from_agent_uuid: str,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    async def spawn_agent(
        self, params: Mapping[str, object], *, spawner: str
    ) -> dict[str, object]: ...

    async def interrupt_agent(
        self, target: int | str, *, message: str | None = None, operation_key: str | None = None
    ) -> dict[str, object]: ...

    async def list_machines(self) -> list[dict[str, object]]: ...

    async def list_schedules(self) -> list[dict[str, object]]: ...

    async def get_schedule(self, schedule_id: int) -> dict[str, object]: ...

    async def create_schedule(
        self,
        *,
        name: str,
        trigger_kind: str,
        message: str,
        target_agent: int | str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        description: str | None = None,
        enabled: bool = True,
        creator: str | None = None,
    ) -> dict[str, object]: ...

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]: ...

    async def memory_search(self, query: str, *, k: int = 5) -> list[dict[str, object]]: ...

    async def memory_read(self, path: str) -> dict[str, object]: ...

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
    ) -> dict[str, object]: ...

    async def delete_subscription(self, subscription_id: str) -> bool: ...


def _single_ack_id(args: Mapping[str, object]) -> int:
    ids = args.get("inbox_ids")
    if not is_object_list(ids) or len(ids) != 1 or type(ids[0]) is not int:
        raise ValueError("Client inbox ACK requires exactly one integer inbox ID")
    return ids[0]


def _rpc_error(
    rpc_id: object, code: int, message: str, *, data: Mapping[str, object] | None = None
) -> dict[str, object]:
    err: dict[str, object] = {"code": code, "message": message}
    if data is not None:
        err["data"] = dict(data)
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _rpc_ok(rpc_id: object, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


@dataclass(frozen=True, slots=True)
class _CallerContext:
    principal: str | None = None
    caller_header: str | None = None
    client_pairing: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class McpTool:
    name: str
    descriptor: dict[str, object]
    call: Callable[[object, str | None], Awaitable[dict[str, object]]]

    @classmethod
    def bind[Input: BaseModel, Output: BaseModel](
        cls,
        name: str,
        description: str,
        query: type[Input],
        result: type[Output],
        handler: Callable[[Input, str | None], Awaitable[Output]],
    ) -> McpTool:
        async def call(args: object, principal: str | None) -> dict[str, object]:
            if not is_object_dict(args):
                raise ValueError("tools/call arguments must be an object")
            page = await handler(query.model_validate(args), principal)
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


@dataclass(slots=True)
class McpService:
    backend: ClusterMcpBackend
    tools: tuple[McpTool, ...] = field(kw_only=True)
    _bound_tools: dict[str, McpTool] = field(init=False, repr=False)
    hub: EventHub | None = None
    allow_loopback_webhooks: bool = False
    allow_fake_ip_webhooks: bool = False
    resolve_host: Callable[[str], Sequence[str]] | None = None

    client_inbox: ClientInbox | None = None

    def __post_init__(self) -> None:
        existing = {tool["name"] for tool in (*CALLER_TOOLS, *TOOLS)}
        self._bound_tools = {}
        for tool in self.tools:
            if tool.name in existing or tool.name in self._bound_tools:
                raise ValueError(f"Duplicate MCP tool: {tool.name}")
            self._bound_tools[tool.name] = tool

    async def _require_caller_uuid(self, args: Mapping[str, object], ctx: _CallerContext) -> str:
        caller = args.get("caller")
        if not isinstance(caller, str) or not caller.strip():
            raise ValueError(f"caller is required. {CALLER_IDENTITY_RECOVERY}")
        if ctx.caller_header is not None and ctx.caller_header.strip() != caller:
            raise ValueError(
                f"X-Meiva-Agent-UUID disagrees with caller. {CALLER_IDENTITY_RECOVERY}"
            )
        if not await self.backend.caller_exists(caller):
            raise ValueError(f"Unknown caller UUID {caller!r}. {CALLER_IDENTITY_RECOVERY}")
        return caller

    async def handle_jsonrpc(
        self,
        payload: Mapping[str, object],
        *,
        principal: str | None = None,
        caller_header: str | None = None,
        client_pairing: str | None = None,
    ) -> dict[str, object] | None:
        ctx = _CallerContext(
            principal=principal,
            caller_header=caller_header,
            client_pairing=client_pairing,
        )
        method = payload.get("method")
        rpc_id = payload.get("id")
        raw_params = payload.get("params")
        params: Mapping[str, object] = raw_params if is_object_dict(raw_params) else {}
        if not isinstance(method, str):
            return _rpc_error(rpc_id, -32600, "Invalid JSON-RPC request method")
        if rpc_id is None:
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if isinstance(requested, str) and requested in _SUPPORTED_PROTOCOL_VERSIONS
                else _PROTOCOL_VERSION
            )
            return _rpc_ok(
                rpc_id,
                {
                    "protocolVersion": version,
                    "instructions": IDENTITY_INSTRUCTIONS,
                    "serverInfo": {"name": "meiva-agent-network", "version": "1.0.0"},
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "events": {},
                    },
                },
            )
        if method == "server/discover":
            return _rpc_ok(
                rpc_id,
                {
                    "resultType": "complete",
                    "supportedVersions": ["2026-07-28"],
                    "instructions": IDENTITY_INSTRUCTIONS,
                    "capabilities": {"tools": {}, "events": {}},
                },
            )
        if method == "ping":
            return _rpc_ok(rpc_id, {})
        if method == "tools/list":
            return _rpc_ok(
                rpc_id,
                {
                    "tools": [
                        *CALLER_TOOLS,
                        *(tool.descriptor for tool in self._bound_tools.values()),
                        *TOOLS,
                    ]
                },
            )
        if method == "tools/call":
            return await self._handle_tool_call(rpc_id, params, ctx)
        if method in {"events/list", "events/subscribe", "events/unsubscribe"}:
            return await self._handle_events(rpc_id, method, params, ctx)
        return _rpc_error(rpc_id, -32601, f"Unknown MCP method: {method}")

    async def _handle_tool_call(
        self, rpc_id: object, params: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object]:
        name = params.get("name")
        raw_args = params.get("arguments")
        args: Mapping[str, object] = raw_args if is_object_dict(raw_args) else {}
        if not isinstance(name, str):
            return _rpc_error(rpc_id, -32602, "tools/call requires string tool name")
        try:
            tool = self._bound_tools.get(name)
            if tool is None:
                data = await self._dispatch_tool(name, args, ctx)
            else:
                data = await tool.call(params.get("arguments", {}), ctx.principal)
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

    async def _dispatch_client_inbox(
        self, name: str, args: Mapping[str, object], caller: str, ctx: _CallerContext
    ) -> dict[str, object] | None:
        inbox = self.client_inbox
        if "binding_id" not in args and ctx.client_pairing is None:
            if inbox is not None and await inbox.selected(caller):
                raise PermissionError("The client inbox requires its current binding")
            if name == "report_runtime_state":
                raise PermissionError("Runtime state requires an authenticated pairing")
            return None
        if inbox is None or ctx.principal is None or not ctx.client_pairing:
            raise PermissionError("The client inbox requires an authenticated pairing")
        if name == "display_to_user":
            return await self._publish_client(inbox, args, caller, ctx.client_pairing)
        scope = ClientScope(caller, McpArgs.req_str(args, "binding_id"), ctx.client_pairing)
        cascade = McpArgs.req_str(args, "cascade_id")
        if name == "report_runtime_state":
            return await self._report_client_status(inbox, args, scope, cascade)
        if name == "get_inbox":
            after, limit = McpArgs.opt_int(args, "after_id"), McpArgs.opt_int(args, "limit")
            items = await inbox.pull(
                scope,
                cascade,
                after_id=0 if after is None else after,
                limit=50 if limit is None else limit,
            )
            return {"agent_uuid": caller, "messages": items}
        return {
            "agent_uuid": caller,
            **await inbox.ack(
                scope, cascade, _single_ack_id(args), native_key=McpArgs.opt_str(args, "native_key")
            ),
        }

    @staticmethod
    async def _report_client_status(
        inbox: ClientInbox,
        args: Mapping[str, object],
        scope: ClientScope,
        cascade: str,
    ) -> dict[str, object]:
        status = args.get("status")
        if status not in ("running", "idle", "unavailable"):
            raise ValueError("Invalid attached RunStatus")
        await inbox.report_runtime_state(scope, cascade, status)
        return {"agent_uuid": scope.agent_uuid}

    @staticmethod
    async def _publish_client(
        inbox: ClientInbox,
        args: Mapping[str, object],
        caller: str,
        pairing: str,
    ) -> dict[str, object]:
        expect = McpArgs.opt_str(args, "binding_id") or ""
        cascade = McpArgs.opt_str(args, "cascade_id")
        if bool(expect) != (cascade is not None):
            raise ValueError("Publication expects both the binding and the Cascade")
        return dict(
            await inbox.publish(
                ClientScope(caller, expect, pairing),
                cascade,
                McpArgs.req_str(args, "content"),
                operation_key=McpArgs.opt_str(args, "operation_key"),
                suggestions=tuple(McpArgs.opt_str_list(args, "suggestions") or ()),
                inbox_id=McpArgs.opt_int(args, "inbox_id"),
                native_key=McpArgs.opt_str(args, "native_key"),
            )
        )

    async def _dispatch_self_inbox(
        self,
        name: str,
        args: Mapping[str, object],
        caller_uuid: str,
        client: ClientScope | None,
    ) -> dict[str, object] | None:
        if name == "set_label":
            return await self.backend.set_label(
                caller_uuid, McpArgs.str_allow_empty(args, "label"), client=client
            )
        if name == "get_inbox":
            after_id, limit = McpArgs.opt_int(args, "after_id"), McpArgs.opt_int(args, "limit")
            items = await self.backend.get_inbox(
                caller_uuid,
                unread_only=McpArgs.bool_val(args, "unread_only", default=True),
                after_id=0 if after_id is None else after_id,
                limit=50 if limit is None else limit,
            )
            return {"agent_uuid": caller_uuid, "messages": items}
        if name == "ack_inbox":
            raw_ids = args.get("inbox_ids")
            if not is_object_list(raw_ids):
                raise ValueError("ack_inbox requires integer list inbox_ids")
            ids: list[int] = []
            for item in raw_ids:
                if isinstance(item, bool) or not isinstance(item, int):
                    raise TypeError("inbox_ids entries must be integers")
                ids.append(item)
            return {
                "agent_uuid": caller_uuid,
                "acked": await self.backend.ack_inbox(caller_uuid, ids),
            }
        return None

    async def _dispatch_self_user(
        self,
        name: str,
        args: Mapping[str, object],
        caller_uuid: str,
        client: ClientScope | None,
    ) -> dict[str, object]:
        if name == "display_to_user":
            return await self.backend.display_to_user(
                caller_uuid,
                McpArgs.req_str(args, "content"),
                suggestions=McpArgs.opt_str_list(args, "suggestions"),
                inbox_id=McpArgs.opt_int(args, "inbox_id"),
                operation_key=McpArgs.opt_str(args, "operation_key"),
            )
        if name == "ask":
            return await self.backend.ask(
                caller_uuid,
                validate_ask_questions(args.get("questions")),
                operation_key=McpArgs.opt_str(args, "operation_key"),
                client=client,
            )
        if name == "close_question":
            return await self.backend.close_question(
                caller_uuid, McpArgs.req_int(args, "question_id"), client=client
            )
        if name == "list_open_questions":
            return {
                "agent_uuid": caller_uuid,
                "questions": await self.backend.list_open_questions(caller_uuid, client=client),
            }
        if name == "set_steps":
            return await self.backend.set_steps(
                caller_uuid, validate_set_steps(args), client=client
            )
        raise ValueError(f"Unknown tool: {name}")

    async def _dispatch_agent_tool(
        self, name: str, args: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object] | None:
        if name == "get_status":
            return await self.backend.get_status(McpArgs.target(args, "agent"))
        if name == "get_last_message":
            return await self.backend.get_last_message(McpArgs.target(args, "agent"))
        if name == "send_message":
            caller_uuid = await self._require_caller_uuid(args, ctx)
            return await self.backend.send_message(
                McpArgs.target(args, "to"),
                McpArgs.req_str(args, "content"),
                from_agent_uuid=caller_uuid,
                operation_key=McpArgs.opt_str(args, "operation_key"),
            )
        if name == "spawn_agent":
            caller_uuid = await self._require_caller_uuid(args, ctx)
            _ = McpArgs.req_str(args, "model")
            _ = McpArgs.opt_bool(args, "display_to_user")
            _ = McpArgs.opt_target(args, "fork_from")
            spawn_args = {key: value for key, value in args.items() if key != "caller"}
            return await self.backend.spawn_agent(spawn_args, spawner=caller_uuid)
        if name == "interrupt_agent":
            return await self.backend.interrupt_agent(
                McpArgs.target(args, "agent"),
                message=McpArgs.opt_str(args, "message"),
                operation_key=McpArgs.opt_str(args, "operation_key"),
            )
        if name == "list_machines":
            return {"machines": await self.backend.list_machines()}
        return None

    async def _dispatch_schedule_and_memory(
        self, name: str, args: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object] | None:
        if name == "list_schedules":
            return {"schedules": await self.backend.list_schedules()}
        if name == "get_schedule":
            return await self.backend.get_schedule(McpArgs.req_int(args, "schedule_id"))
        if name == "create_schedule":
            return await self._create_schedule(args, ctx)
        if name == "manage_schedule":
            action = McpArgs.req_str(args, "action")
            if action not in _SCHEDULE_ACTIONS:
                raise ValueError(
                    f"manage_schedule action must be one of {sorted(_SCHEDULE_ACTIONS)}"
                )
            return await self.backend.manage_schedule(McpArgs.req_int(args, "schedule_id"), action)
        if name == "memory_search":
            query = McpArgs.req_str(args, "query")
            raw_k = McpArgs.opt_int(args, "k")
            k = 5 if raw_k is None else raw_k
            if not 1 <= k <= 50:
                raise ValueError("k must be between 1 and 50")
            return {"query": query, "results": await self.backend.memory_search(query, k=k)}
        if name == "memory_read":
            path = validate_relative_memory_path(McpArgs.req_str(args, "path"))
            return await self.backend.memory_read(path)
        return None

    async def _create_schedule(
        self, args: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object]:
        name = McpArgs.req_str(args, "name")
        trigger_kind = McpArgs.req_str(args, "trigger_kind")
        if trigger_kind not in _SCHEDULE_TRIGGERS:
            raise ValueError(f"trigger_kind must be one of {sorted(_SCHEDULE_TRIGGERS)}")
        message = McpArgs.req_str(args, "message")
        run_at = McpArgs.opt_str(args, "run_at")
        cron_expr = McpArgs.opt_str(args, "cron_expr")
        interval_seconds = McpArgs.opt_int(args, "interval_seconds")
        if trigger_kind == "at":
            if not run_at:
                raise ValueError("trigger_kind='at' requires run_at")
            parsed_run_at = datetime.fromisoformat(run_at)
            if parsed_run_at.utcoffset() is None:
                raise ValueError("run_at must be timezone-aware ISO-8601")
        elif trigger_kind == "cron":
            if not cron_expr or not cron_expr.strip():
                raise ValueError("trigger_kind='cron' requires cron_expr")
        elif interval_seconds is None or interval_seconds < 30:
            raise ValueError("trigger_kind='every' requires interval_seconds >= 30")
        raw_timeout = McpArgs.opt_int(args, "timeout_seconds")
        timeout_seconds = 600 if raw_timeout is None else raw_timeout
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be >= 1")
        return await self.backend.create_schedule(
            name=name,
            trigger_kind=trigger_kind,
            message=message,
            target_agent=McpArgs.opt_target(args, "target_agent"),
            run_at=run_at,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            timezone=McpArgs.opt_str(args, "timezone"),
            timeout_seconds=timeout_seconds,
            description=McpArgs.opt_str(args, "description"),
            enabled=McpArgs.bool_val(args, "enabled", default=True),
            creator=(await self._require_caller_uuid(args, ctx) if "caller" in args else None),
        )

    async def _dispatch_tool(
        self, name: str, args: Mapping[str, object], ctx: _CallerContext
    ) -> dict[str, object]:
        if name == "register_agent":
            if set(args) != {"label"}:
                raise ValueError(
                    "register_agent requires only a label. " + CALLER_IDENTITY_RECOVERY
                )
            return await self.backend.register_agent(McpArgs.req_str(args, "label"))
        if name in _SELF_SCOPED_TOOLS:
            return await self._dispatch_scoped_tool(name, args, ctx)
        for handler in (self._dispatch_agent_tool, self._dispatch_schedule_and_memory):
            res = await handler(name, args, ctx)
            if res is not None:
                return res
        raise ValueError(f"Unknown tool: {name}")

    async def _dispatch_scoped_tool(
        self,
        name: str,
        args: Mapping[str, object],
        ctx: _CallerContext,
    ) -> dict[str, object]:
        caller_uuid = await self._require_caller_uuid(args, ctx)
        if name in {"get_inbox", "ack_inbox", "display_to_user", "report_runtime_state"}:
            result = await self._dispatch_client_inbox(name, args, caller_uuid, ctx)
            if result is not None:
                return result
        client = None
        if ctx.client_pairing is not None and ctx.principal is not None:
            client = ClientScope(
                caller_uuid, McpArgs.opt_str(args, "binding_id") or "", ctx.client_pairing
            )
        if client is None and not await self.backend.has_mcp_inbox(caller_uuid):
            raise ValueError("This caller's own tools are available through its own runtime.")
        self_args = {
            key: value for key, value in args.items() if key not in ("caller", "binding_id")
        }
        res = await self._dispatch_self_inbox(name, self_args, caller_uuid, client)
        return (
            res
            if res is not None
            else await self._dispatch_self_user(name, self_args, caller_uuid, client)
        )

    async def _resolve_event_target_uuid(self, ctx: _CallerContext, raw_args: object) -> str:
        target = McpEventParams.parse_arguments(raw_args)
        if target is None:
            raise ValueError(
                "Provide the agent UUID as arguments.agent_uuid. " + CALLER_IDENTITY_RECOVERY
            )
        if ctx.caller_header is not None and ctx.caller_header.strip() != target:
            raise ValueError("X-Meiva-Agent-UUID disagrees with arguments.agent_uuid")
        if not await self.backend.has_mcp_inbox(target):
            raise ValueError(f"Unknown agent UUID {target!r}. {CALLER_IDENTITY_RECOVERY}")
        return target

    async def _subscribe_event(
        self, ctx: _CallerContext, params: Mapping[str, object]
    ) -> dict[str, object]:
        name = McpArgs.req_str(params, "name")
        if name != MCP_INBOX_EVENT_NAME:
            raise ValueError(f"Unsupported event name: {name!r}")
        target_uuid = await self._resolve_event_target_uuid(ctx, params.get("arguments"))
        raw_url, secret = McpEventParams.parse_delivery(params.get("delivery"), require_secret=True)
        if secret is None:
            raise ValueError("delivery.secret is required")
        validated_url = validate_webhook_url(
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
        principal_key = ctx.principal or ""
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
            (MCP_INBOX_EVENT_NAME,),
            "webhook",
            validated_url,
            secret,
            subscription_id=sub_id,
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
        if name != MCP_INBOX_EVENT_NAME:
            raise ValueError(f"Unsupported event name: {name!r}")
        target_uuid = await self._resolve_event_target_uuid(ctx, params.get("arguments"))
        raw_url, _ = McpEventParams.parse_delivery(params.get("delivery"), require_secret=False)
        validated_url = validate_webhook_url(
            raw_url,
            allow_loopback=self.allow_loopback_webhooks,
            allow_fake_ip=self.allow_fake_ip_webhooks,
            resolve_host=self.resolve_host,
        )
        sub_id = McpEventParams.subscription_id(
            ctx.principal or "", validated_url, name, {"agent_uuid": target_uuid}
        )
        _ = await self.backend.delete_subscription(sub_id)
        _log.warning(
            "MCP events/unsubscribe ok sub_id=%s agent_uuid=%s host=%s",
            sub_id,
            target_uuid,
            safe_url_host(validated_url),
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
