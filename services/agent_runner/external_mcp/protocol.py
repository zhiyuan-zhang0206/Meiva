from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Final, Protocol

from base.host.boundary.json_values import is_object_dict, is_object_list

from ._tool_schemas import SUPPORTED_EVENT_TYPES, TOOLS
from .webhooks import validate_webhook_url

_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_SUPPORTED_PROTOCOL_VERSIONS: Final[tuple[str, ...]] = ("2025-06-18", "2025-03-26")
_ASK_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"title", "content", "type", "options", "note_suggestion"}
)
_ASK_OPTION_KEYS: Final[frozenset[str]] = frozenset({"id", "label", "description"})
_ASK_TYPES: Final[frozenset[str]] = frozenset({"text", "single_select", "multi_select"})
_SCHEDULE_TRIGGERS: Final[frozenset[str]] = frozenset({"at", "cron", "every"})
_SCHEDULE_ACTIONS: Final[frozenset[str]] = frozenset({"enable", "disable", "cancel", "run_now"})
_WORK_STEP_KINDS: Final[frozenset[str]] = frozenset(
    {"agent_reasoning", "agent_code", "code_output"}
)
_WORK_STEP_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "item_id",
        "kind",
        "payload",
        "summary",
        "source",
        "created_at",
        "started_at",
        "ended_at",
        "activity_pending",
    }
)


class ClusterMcpBackend(Protocol):
    async def claim_identity(
        self, client_name: str, label: str | None, harness: str
    ) -> dict[str, object]: ...

    async def set_label(self, agent_alias: int, label: str) -> dict[str, object]: ...

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int: ...

    async def display_to_user(
        self,
        agent_alias: int,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    async def ask(
        self,
        agent_alias: int,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    async def close_question(self, agent_alias: int, question_id: int) -> dict[str, object]: ...

    async def list_open_questions(self, agent_alias: int) -> list[dict[str, object]]: ...

    async def report_work_steps(
        self,
        agent: int | str | None,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]: ...

    async def list_agents(
        self,
        *,
        display_to_user: bool | None = None,
        query: str | None = None,
        kind: str | None = None,
        host: str | None = None,
        harness: str | None = None,
        status: str | None = None,
        before_alias: int | None = None,
        limit: int = 100,
    ) -> dict[str, object]: ...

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

    async def interrupt_agent(
        self,
        target: int | str,
        *,
        message: str | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]: ...

    async def list_machines(self) -> list[dict[str, object]]: ...

    async def list_schedules(self) -> list[dict[str, object]]: ...

    async def get_schedule(self, schedule_id: int) -> dict[str, object]: ...

    async def create_schedule(
        self,
        *,
        name: str,
        trigger_kind: str,
        message: str | None = None,
        script: str | None = None,
        target_agent: int | str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        description: str | None = None,
        enabled: bool = True,
        machine: str | None = None,
        owner_agent: int | str | None = None,
    ) -> dict[str, object]: ...

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]: ...

    async def memory_search(self, query: str, *, k: int = 5) -> list[dict[str, object]]: ...

    async def memory_read(self, path: str) -> dict[str, object]: ...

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


def _str_allow_empty_arg(args: Mapping[str, object], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise TypeError(f"Expected string for {key!r}")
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


def _opt_bool_arg(args: Mapping[str, object], key: str) -> bool | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise TypeError(f"Expected boolean for {key!r}")
    return value


def _bool_arg(args: Mapping[str, object], key: str, *, default: bool) -> bool:
    value = _opt_bool_arg(args, key)
    return default if value is None else value


def _opt_str_list_arg(args: Mapping[str, object], key: str) -> tuple[str, ...] | None:
    value = args.get(key)
    if value is None:
        return None
    if not is_object_list(value):
        raise TypeError(f"Expected array of strings for {key!r}")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"{key!r} entries must be strings")
        out.append(item)
    return tuple(out)


def _target_arg(args: Mapping[str, object], key: str) -> int | str:
    value = args.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValueError(f"Expected integer alias or UUID string for {key!r}")


def _opt_target_arg(args: Mapping[str, object], key: str) -> int | str | None:
    if args.get(key) is None:
        return None
    return _target_arg(args, key)


def _validate_ask_options(raw_options: object, index: int) -> list[dict[str, object]]:
    if not is_object_list(raw_options) or not 1 <= len(raw_options) <= 20:
        raise ValueError(f"questions[{index}].options must contain 1 to 20 options")
    seen_ids: set[str] = set()
    options: list[dict[str, object]] = []
    for opt_idx, raw_opt in enumerate(raw_options):
        if not is_object_dict(raw_opt):
            raise TypeError(f"questions[{index}].options[{opt_idx}] must be an object")
        unknown = set(raw_opt) - _ASK_OPTION_KEYS
        if unknown:
            raise ValueError(
                f"questions[{index}].options[{opt_idx}] has unknown keys: {sorted(unknown)}"
            )
        opt_id = _str_arg(raw_opt, "id").strip()
        if opt_id in seen_ids:
            raise ValueError(f"questions[{index}] has duplicate option id {opt_id!r}")
        seen_ids.add(opt_id)
        label = _str_arg(raw_opt, "label").strip()
        entry: dict[str, object] = {"id": opt_id, "label": label}
        if "description" in raw_opt and raw_opt["description"] is not None:
            entry["description"] = _str_arg(raw_opt, "description").strip()
        options.append(entry)
    return options


def _validate_single_ask_question(raw: object, index: int) -> dict[str, object]:
    if not is_object_dict(raw):
        raise TypeError(f"questions[{index}] must be an object")
    unknown = set(raw) - _ASK_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"questions[{index}] has unknown keys: {sorted(unknown)}")
    title = _str_arg(raw, "title").strip()
    if len(title) > 1000:
        raise ValueError(f"questions[{index}].title exceeds 1000 characters")
    qtype = _opt_str_arg(raw, "type") or "text"
    if qtype not in _ASK_TYPES:
        raise ValueError(f"questions[{index}].type must be one of {sorted(_ASK_TYPES)}")
    item: dict[str, object] = {"title": title, "type": qtype}
    content = _opt_str_arg(raw, "content")
    if content is not None:
        if len(content) > 100_000:
            raise ValueError(f"questions[{index}].content exceeds 100000 characters")
        item["content"] = content
    if qtype == "text":
        if raw.get("options") is not None:
            raise ValueError(f"questions[{index}] of type 'text' cannot specify options")
    else:
        item["options"] = _validate_ask_options(raw.get("options"), index)
    if raw.get("note_suggestion") is not None:
        note = _str_arg(raw, "note_suggestion").strip()
        if len(note) > 2000:
            raise ValueError(f"questions[{index}].note_suggestion exceeds 2000 characters")
        item["note_suggestion"] = note
    return item


def _validate_ask_questions(raw_questions: object) -> list[dict[str, object]]:
    if not is_object_list(raw_questions) or not raw_questions:
        raise ValueError("questions must be a non-empty array of question objects")
    return [_validate_single_ask_question(raw, index) for index, raw in enumerate(raw_questions)]


def _validate_work_step(raw: object, index: int) -> dict[str, object]:
    if not is_object_dict(raw):
        raise TypeError(f"steps[{index}] must be an object")
    unknown = set(raw) - _WORK_STEP_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"steps[{index}] has unknown keys: {sorted(unknown)}")
    item_id = _str_arg(raw, "item_id").strip()
    kind = _str_arg(raw, "kind").strip()
    if kind not in _WORK_STEP_KINDS:
        raise ValueError(f"steps[{index}].kind must be one of {sorted(_WORK_STEP_KINDS)}")
    payload = _opt_str_arg(raw, "payload")
    if payload is None:
        payload = _opt_str_arg(raw, "summary")
    if payload is None:
        raise ValueError(f"steps[{index}] requires 'payload' (or 'summary') string")
    step: dict[str, object] = {"item_id": item_id, "kind": kind, "payload": payload}
    for key in ("source", "created_at", "started_at", "ended_at"):
        val = _opt_str_arg(raw, key)
        if val is not None:
            step[key] = val
    pending = _opt_bool_arg(raw, "activity_pending")
    if pending is not None:
        step["activity_pending"] = pending
    return step


def _validate_work_steps(raw_steps: object) -> list[dict[str, object]]:
    if not is_object_list(raw_steps) or not raw_steps:
        raise ValueError("steps must be a non-empty array of work step objects")
    return [_validate_work_step(raw, index) for index, raw in enumerate(raw_steps)]


def _validate_relative_memory_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned or cleaned.startswith(("/", "~")) or "\\" in cleaned:
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    return cleaned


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
            return _rpc_ok(rpc_id, {"tools": list(TOOLS)})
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

    async def _dispatch_identity_and_inbox(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "claim_identity":
            return await self.backend.claim_identity(
                _str_arg(args, "client_name"),
                _opt_str_arg(args, "label"),
                _opt_str_arg(args, "harness") or "external_mcp",
            )
        if name == "set_label":
            return await self.backend.set_label(
                _int_arg(args, "agent_alias"),
                _str_allow_empty_arg(args, "label"),
            )
        if name == "get_inbox":
            alias = _int_arg(args, "agent_alias")
            after_id = _opt_int_arg(args, "after_id")
            limit = _opt_int_arg(args, "limit")
            items = await self.backend.get_inbox(
                alias,
                unread_only=_bool_arg(args, "unread_only", default=True),
                after_id=0 if after_id is None else after_id,
                limit=50 if limit is None else limit,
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
        return None

    async def _dispatch_user_tool(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "display_to_user":
            return await self.backend.display_to_user(
                _int_arg(args, "agent_alias"),
                _str_arg(args, "content"),
                suggestions=_opt_str_list_arg(args, "suggestions"),
                inbox_id=_opt_int_arg(args, "inbox_id"),
                operation_key=_opt_str_arg(args, "operation_key"),
            )
        if name == "ask":
            questions = _validate_ask_questions(args.get("questions"))
            return await self.backend.ask(
                _int_arg(args, "agent_alias"),
                questions,
                operation_key=_opt_str_arg(args, "operation_key"),
            )
        if name == "close_question":
            return await self.backend.close_question(
                _int_arg(args, "agent_alias"),
                _int_arg(args, "question_id"),
            )
        if name == "list_open_questions":
            alias = _int_arg(args, "agent_alias")
            return {
                "agent_alias": alias,
                "questions": await self.backend.list_open_questions(alias),
            }
        if name == "report_work_steps":
            agent_alias = _opt_int_arg(args, "agent_alias")
            agent_id = _opt_target_arg(args, "agent_id")
            target: int | str | None = agent_alias if agent_alias is not None else agent_id
            turn_key = _opt_str_arg(args, "turn_key")
            if turn_key is not None:
                turn_key = turn_key.strip()
                if not turn_key:
                    raise ValueError("turn_key must not be blank")
            inbox_id = _opt_int_arg(args, "inbox_id")
            if inbox_id is not None and inbox_id < 1:
                raise ValueError("inbox_id must be >= 1")
            display_id = _opt_int_arg(args, "display_id")
            if display_id is not None and display_id < 1:
                raise ValueError("display_id must be >= 1")
            steps = _validate_work_steps(args.get("steps"))
            return await self.backend.report_work_steps(
                target,
                steps,
                turn_key=turn_key,
                inbox_id=inbox_id,
                display_id=display_id,
            )
        return None

    async def _list_agents(self, args: Mapping[str, object]) -> dict[str, object]:
        query = _opt_str_arg(args, "query")
        if query is not None and len(query) > 200:
            raise ValueError("query must be at most 200 characters")
        kind = _opt_str_arg(args, "kind")
        if kind is not None and kind not in {"cluster", "external"}:
            raise ValueError("kind must be 'cluster' or 'external'")
        before_alias = _opt_int_arg(args, "before_alias")
        if before_alias is not None and before_alias < 1:
            raise ValueError("before_alias must be >= 1")
        raw_limit = _opt_int_arg(args, "limit")
        limit = 100 if raw_limit is None else raw_limit
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        return await self.backend.list_agents(
            display_to_user=_opt_bool_arg(args, "display_to_user"),
            query=query,
            kind=kind,
            host=_opt_str_arg(args, "host"),
            harness=_opt_str_arg(args, "harness"),
            status=_opt_str_arg(args, "status"),
            before_alias=before_alias,
            limit=limit,
        )

    async def _dispatch_agent_tool(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "list_agents":
            return await self._list_agents(args)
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
            _ = _str_arg(args, "model")
            _ = _opt_bool_arg(args, "display_to_user")
            _ = _opt_target_arg(args, "fork_from")
            return await self.backend.spawn_agent(args)
        if name == "interrupt_agent":
            return await self.backend.interrupt_agent(
                _target_arg(args, "agent"),
                message=_opt_str_arg(args, "message"),
                operation_key=_opt_str_arg(args, "operation_key"),
            )
        if name == "list_machines":
            return {"machines": await self.backend.list_machines()}
        return None

    async def _dispatch_schedule_and_memory(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "list_schedules":
            return {"schedules": await self.backend.list_schedules()}
        if name == "get_schedule":
            return await self.backend.get_schedule(_int_arg(args, "schedule_id"))
        if name == "create_schedule":
            return await self._create_schedule(args)
        if name == "manage_schedule":
            action = _str_arg(args, "action")
            if action not in _SCHEDULE_ACTIONS:
                raise ValueError(
                    f"manage_schedule action must be one of {sorted(_SCHEDULE_ACTIONS)}"
                )
            return await self.backend.manage_schedule(_int_arg(args, "schedule_id"), action)
        if name == "memory_search":
            query = _str_arg(args, "query")
            raw_k = _opt_int_arg(args, "k")
            k = 5 if raw_k is None else raw_k
            if not 1 <= k <= 50:
                raise ValueError("k must be between 1 and 50")
            return {"query": query, "results": await self.backend.memory_search(query, k=k)}
        if name == "memory_read":
            path = _validate_relative_memory_path(_str_arg(args, "path"))
            return await self.backend.memory_read(path)
        return None

    async def _create_schedule(self, args: Mapping[str, object]) -> dict[str, object]:
        name = _str_arg(args, "name")
        trigger_kind = _str_arg(args, "trigger_kind")
        if trigger_kind not in _SCHEDULE_TRIGGERS:
            raise ValueError(f"trigger_kind must be one of {sorted(_SCHEDULE_TRIGGERS)}")
        message = _opt_str_arg(args, "message")
        script = _opt_str_arg(args, "script")
        if (script is None) == (message is None):
            raise ValueError("Exactly one of script or message is required")
        run_at = _opt_str_arg(args, "run_at")
        cron_expr = _opt_str_arg(args, "cron_expr")
        interval_seconds = _opt_int_arg(args, "interval_seconds")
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
        raw_timeout = _opt_int_arg(args, "timeout_seconds")
        timeout_seconds = 600 if raw_timeout is None else raw_timeout
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be >= 1")
        return await self.backend.create_schedule(
            name=name,
            trigger_kind=trigger_kind,
            message=message,
            script=script,
            target_agent=_opt_target_arg(args, "target_agent"),
            run_at=run_at,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            timezone=_opt_str_arg(args, "timezone"),
            timeout_seconds=timeout_seconds,
            description=_opt_str_arg(args, "description"),
            enabled=_bool_arg(args, "enabled", default=True),
            machine=_opt_str_arg(args, "machine"),
            owner_agent=_opt_target_arg(args, "owner_agent"),
        )

    async def _dispatch_event_tool(
        self, name: str, args: Mapping[str, object]
    ) -> dict[str, object] | None:
        if name == "subscribe_events":
            return await self._subscribe_events(args)
        if name == "unsubscribe_events":
            sub_id = _str_arg(args, "subscription_id")
            removed = await self.backend.delete_subscription(sub_id)
            return {"subscription_id": sub_id, "deleted": removed}
        if name == "list_subscriptions":
            alias = _opt_int_arg(args, "agent_alias")
            return {
                "event_types": list(SUPPORTED_EVENT_TYPES),
                "subscriptions": await self.backend.list_subscriptions(alias),
            }
        return None

    async def _dispatch_tool(self, name: str, args: Mapping[str, object]) -> dict[str, object]:
        for handler in (
            self._dispatch_identity_and_inbox,
            self._dispatch_user_tool,
            self._dispatch_agent_tool,
            self._dispatch_schedule_and_memory,
            self._dispatch_event_tool,
        ):
            res = await handler(name, args)
            if res is not None:
                return res
        raise ValueError(f"Unknown tool: {name}")

    async def _subscribe_events(self, params: Mapping[str, object]) -> dict[str, object]:
        alias = _int_arg(params, "agent_alias")
        raw_types = params.get("event_types", list(SUPPORTED_EVENT_TYPES))
        if not is_object_list(raw_types):
            raise TypeError("event_types must be an array of strings")
        parsed_types: list[str] = []
        for item in raw_types:
            if not isinstance(item, str):
                raise TypeError("event_types entries must be strings")
            if item not in SUPPORTED_EVENT_TYPES:
                raise ValueError(f"Unsupported event type: {item!r}")
            parsed_types.append(item)
        if not parsed_types:
            raise ValueError("event_types must be non-empty")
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
            alias, tuple(parsed_types), mode, validated_url, hmac_secret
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
                        "event_types": list(SUPPORTED_EVENT_TYPES),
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
            after_id = _opt_int_arg(params, "after_id")
            limit = _opt_int_arg(params, "limit")
            events = await self.backend.poll_events(
                alias,
                after_id=0 if after_id is None else after_id,
                limit=50 if limit is None else limit,
            )
            return _rpc_ok(rpc_id, {"events": events})
        except (TypeError, ValueError, KeyError, LookupError) as exc:
            return _rpc_error(rpc_id, -32602, str(exc))
