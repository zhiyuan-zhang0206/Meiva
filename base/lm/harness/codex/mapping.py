from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextCompacted,
    ContextUsage,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    Usage,
    command_output_text,
)
from base.host.boundary.json_values import is_object_dict, is_object_list

type JsonObject = dict[str, object]
type RequestParams = Mapping[str, object]


def _as_object(value: object) -> JsonObject:
    return value if is_object_dict(value) else {}


def _as_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


# meiva:note
# Codex speaks ThreadItem, not the bridge's own vocabulary: a `commandExecution`
# item is one tool use whose result arrives as the same item completed.
# meiva:link base/lm/harness/codex/docs/codex.md


def text_delta(params: RequestParams, turn_id: str, *, reply: bool = False) -> list[TextDelta]:
    delta = _as_text(params.get("delta"))
    if not delta:
        return []
    return [
        TextDelta(
            turn_id=turn_id,
            text=delta,
            block=_as_text(params.get("itemId")),
            reply_evidence="codex_reply" if reply else None,
        )
    ]


def item_event(params: RequestParams, *, phase: str, turn_id: str) -> list[ArpEvent]:
    item = _as_object(params.get("item"))
    if not item:
        return []
    kind = _as_text(item.get("type"))
    if kind == "reasoning":
        return _reasoning(item, phase, turn_id)
    if kind == "commandExecution":
        return _command(item, phase, turn_id)
    if kind == "fileChange":
        return _file_change(item, phase, turn_id)
    if kind == "mcpToolCall":
        return _mcp_call(item, phase, turn_id)
    if kind == "dynamicToolCall":
        return _dynamic_tool(item, phase, turn_id)
    if kind == "collabAgentToolCall":
        return _collab_call(item, phase, turn_id)
    if kind == "webSearch":
        return _web_search(item, phase, turn_id)
    if kind == "contextCompaction" and phase == "completed":
        return [ContextCompacted(turn_id=turn_id)]
    return []


def _reasoning(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    if phase != "completed":
        return []
    block = _as_text(item.get("id")) or None
    for field in ("summary", "content"):
        raw = item.get(field)
        if is_object_list(raw):
            parts = [s.strip() for s in raw if isinstance(s, str) and s.strip()]
            if parts:
                return [ReasoningText(turn_id=turn_id, text="\n\n".join(parts), block=block)]
        elif isinstance(raw, str) and raw.strip():
            return [ReasoningText(turn_id=turn_id, text=raw.strip(), block=block)]
    return []


def assistant_text(item: RequestParams, *, final_only: bool = False) -> str | None:
    if _as_text(item.get("type")) != "agentMessage":
        return None
    if final_only and item.get("phase") not in {None, "final_answer"}:
        return None
    text = _as_text(item.get("text"))
    return text or None


# meiva:note
# `inputTokens` already totals the prompt: `cachedInputTokens` is a subset of it,
# as the CLI's own `total_tokens` (input + output) shows, so nothing is added here.
# The other two adapters translate into the same shape; see `Usage` in
# `base/api_contracts/harness/arp/events.py`.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class TokenUsage:
    usage: Usage
    context: ContextUsage | None


def token_usage_from(params: RequestParams, *, turn_id: str | None = None) -> TokenUsage:
    token_usage = _as_object(params.get("tokenUsage"))
    last = _as_object(token_usage.get("last"))
    usage = (
        Usage(
            input_tokens=_as_int(last.get("inputTokens")) or 0,
            output_tokens=_as_int(last.get("outputTokens")) or 0,
            cache_creation_input_tokens=_as_int(last.get("cacheWriteInputTokens")) or 0,
            cache_read_input_tokens=_as_int(last.get("cachedInputTokens")) or 0,
        )
        if last
        else Usage()
    )
    used = _as_int(last.get("totalTokens"))
    window = _as_int(token_usage.get("modelContextWindow"))
    context = (
        None
        if used is None or used < 0
        else ContextUsage(
            used_tokens=used,
            window_tokens=window if window is not None and window > 0 else None,
            turn_id=turn_id,
        )
    )
    return TokenUsage(usage=usage, context=context)


@dataclass(frozen=True, slots=True)
class TurnFields:
    status: str
    error_message: str | None
    duration_ms: int
    error_code: str | None = None

    @classmethod
    def parse(cls, turn: RequestParams) -> TurnFields:
        error = _as_object(turn.get("error"))
        return cls(
            status=_as_text(turn.get("status")) or "unknown",
            error_message=_as_text(error.get("message")),
            duration_ms=_as_int(turn.get("durationMs")) or 0,
            error_code=codex_error_code(error),
        )


def codex_error_code(error: RequestParams) -> str | None:
    code = _as_text(error.get("codexErrorInfo"))
    if code is None and error.get("message") == "usage limit reached":
        return "usageLimitExceeded"
    return code


def approval_denial(method: str, params: RequestParams) -> str:
    if method == "item/commandExecution/requestApproval":
        command = _as_text(params.get("command"))
        return f"command: {command}" if command else "command"
    if method == "item/fileChange/requestApproval":
        return "file change"
    if method == "item/permissions/requestApproval":
        return "permissions"
    if method == "mcpServer/elicitation/request":
        server = _as_text(params.get("serverName"))
        return f"mcp elicitation: {server}" if server else "mcp elicitation"
    return method


def _command(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id")) or ""
    if phase == "started":
        return [
            ToolUse(
                turn_id=turn_id,
                tool_use_id=identifier,
                name="command",
                tool_input={
                    "command": _as_text(item.get("command")) or "",
                    "cwd": item.get("cwd"),
                },
            )
        ]
    status = _as_text(item.get("status")) or ""
    exit_code = _as_int(item.get("exitCode"))
    failed = status in {"failed", "declined"} or (exit_code is not None and exit_code != 0)
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=failed,
            content=command_output_text(_as_text(item.get("aggregatedOutput")) or "", exit_code),
        )
    ]


def _file_change(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id")) or ""
    raw_changes = item.get("changes")
    paths = _paths(raw_changes)
    changes = _changes(raw_changes)
    if phase == "started":
        tool_input: dict[str, object] = {"paths": paths}
        if changes:
            tool_input["changes"] = changes
        return [
            ToolUse(
                turn_id=turn_id,
                tool_use_id=identifier,
                name="patch",
                tool_input=tool_input,
            )
        ]
    status = _as_text(item.get("status")) or ""
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=status != "completed",
            content=json.dumps({"changes": paths, "status": status}, separators=(",", ":")),
        )
    ]


def _mcp_call(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id")) or ""
    name = f"mcp:{_as_text(item.get('server'))}/{_as_text(item.get('tool'))}"
    if phase == "started":
        return [
            ToolUse(
                turn_id=turn_id,
                tool_use_id=identifier,
                name=name,
                tool_input=_arguments(item.get("arguments")),
            )
        ]
    status = _as_text(item.get("status")) or ""
    payload: object = item.get("result")
    if payload is None:
        payload = item.get("error")
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=status != "completed" or item.get("error") is not None,
            content=json.dumps(payload, ensure_ascii=False),
        )
    ]


def _dynamic_tool(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id")) or ""
    if phase == "started":
        return [
            ToolUse(
                turn_id=turn_id,
                tool_use_id=identifier,
                name=_as_text(item.get("tool")) or "dynamic",
                tool_input=_arguments(item.get("arguments")),
            )
        ]
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=item.get("success") is not True,
            content=json.dumps(item.get("contentItems") or [], ensure_ascii=False),
        )
    ]


def _collab_call(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id"))
    name = _as_text(item.get("tool"))
    if not identifier or not name:
        return []
    if phase == "started":
        tool_input = {
            key: value
            for key in ("receiverThreadIds", "prompt", "model", "reasoningEffort")
            if (value := item.get(key)) is not None
        }
        return [ToolUse(turn_id=turn_id, tool_use_id=identifier, name=name, tool_input=tool_input)]
    status = _as_text(item.get("status"))
    summary = {
        "status": status,
        "receiverThreadIds": item.get("receiverThreadIds"),
        "agentsStates": item.get("agentsStates"),
    }
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=status != "completed",
            content=json.dumps(summary, ensure_ascii=False),
        )
    ]


def _web_search(item: RequestParams, phase: str, turn_id: str) -> list[ArpEvent]:
    identifier = _as_text(item.get("id")) or ""
    if phase == "started":
        return [
            ToolUse(
                turn_id=turn_id,
                tool_use_id=identifier,
                name="web_search",
                tool_input={"query": item.get("query")},
            )
        ]
    summary: dict[str, object] = {"query": item.get("query")}
    if item.get("action") is not None:
        summary["action"] = item.get("action")
    if item.get("results") is not None:
        summary["results"] = item.get("results")
    return [
        ToolResult(
            turn_id=turn_id,
            tool_use_id=identifier,
            is_error=False,
            content=json.dumps(summary, ensure_ascii=False),
        )
    ]


def _paths(value: object) -> list[str]:
    if not is_object_list(value):
        return []
    paths: list[str] = []
    for entry in value:
        path = _as_text(_as_object(entry).get("path"))
        if path is not None:
            paths.append(path)
    return paths


def _changes(value: object) -> list[dict[str, object]]:
    if not is_object_list(value):
        return []
    changes: list[dict[str, object]] = []
    has_detail = False
    for entry in value:
        obj = _as_object(entry)
        path = _as_text(obj.get("path"))
        if path is None:
            continue
        change: dict[str, object] = {"path": path}
        kind_raw = obj.get("kind")
        kind = _as_text(kind_raw) or _as_text(_as_object(kind_raw).get("type"))
        if kind is not None:
            change["kind"] = kind
            has_detail = True
        diff = _as_text(obj.get("diff")) or _as_text(obj.get("patch"))
        if diff is not None:
            change["diff"] = diff
            has_detail = True
        changes.append(change)
    return changes if has_detail else []


def _arguments(value: object) -> dict[str, object]:
    if is_object_dict(value):
        return dict(value)
    return {"arguments": value}
