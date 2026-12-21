"""Track live background commands and recursive subagents for Claude Code sessions."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.external_bridge.wire import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.session import describe

_LABEL_LIMIT = 120
_MAX_COMPLETED_TASKS = 4096
_TERMINAL_TASK_STATUSES = frozenset(
    {"completed", "failed", "killed", "stopped", "cancelled", "canceled", "error"}
)
_NOTIFICATION_TAG = re.compile(r"<(task-id|tool-use-id|status)>(.*?)</\1>", re.DOTALL)


def _opt_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _call_description(name: str, raw_input: object) -> str:
    if is_object_dict(raw_input):
        for key in ("description", "command", "prompt", "subagent_type"):
            found = _opt_str(raw_input.get(key))
            if found is not None:
                return describe(found, limit=_LABEL_LIMIT)
    return describe(name, limit=_LABEL_LIMIT)


@dataclass(frozen=True, slots=True)
class _TrackedTask:
    item_id: str
    call_id: str
    description: str
    started_at: float | None


@dataclass(frozen=True, slots=True)
class _SubagentMeta:
    agent_id: str
    parent_agent_id: str | None
    tool_use_id: str | None
    description: str
    finished: bool
    stopped_by_user: bool


def _read_subagent_metas(subagents_dir: Path | None) -> dict[str, _SubagentMeta]:
    if subagents_dir is None or not subagents_dir.is_dir():
        return {}
    metas: dict[str, _SubagentMeta] = {}
    for meta_path in sorted(subagents_dir.glob("agent-*.meta.json")):
        agent_id = meta_path.name.removesuffix(".meta.json").removeprefix("agent-")
        if not agent_id:
            continue
        try:
            raw = object_of(json.loads, meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not is_object_dict(raw):
            continue
        label = _opt_str(raw.get("description")) or _opt_str(raw.get("name"))
        agent_type = _opt_str(raw.get("agentType"))
        desc = (
            f"{label} ({agent_id})"
            if label is not None
            else (
                f"{agent_type} ({agent_id})"
                if agent_type is not None
                else f"sub-agent ({agent_id})"
            )
        )
        metas[agent_id] = _SubagentMeta(
            agent_id=agent_id,
            parent_agent_id=_opt_str(raw.get("parentAgentId")),
            tool_use_id=_opt_str(raw.get("toolUseId")),
            description=describe(desc, limit=_LABEL_LIMIT),
            finished=raw.get("finished") is True,
            stopped_by_user=raw.get("stoppedByUser") is True,
        )
    return metas


def _count_active_descendants(
    root_id: str,
    children_by_parent: Mapping[str, list[str]],
    metas: Mapping[str, _SubagentMeta],
    completed: frozenset[str],
) -> int:
    visited: set[str] = {root_id}
    stack = list(children_by_parent.get(root_id, ()))
    active = 0
    while stack:
        child_id = stack.pop()
        if child_id in visited:
            continue
        visited.add(child_id)
        meta = metas.get(child_id)
        if meta is None or meta.finished or meta.stopped_by_user:
            continue
        if child_id in completed or (
            meta.tool_use_id is not None and meta.tool_use_id in completed
        ):
            continue
        active += 1
        stack.extend(children_by_parent.get(child_id, ()))
    return active


def _notification_ids(raw: Mapping[str, object]) -> tuple[str | None, str | None, str | None]:
    message = raw.get("message")
    if not is_object_dict(message):
        return None, None, None
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif is_object_list(content):
        parts: list[str] = []
        for block in content:
            if not is_object_dict(block) or block.get("type") != "text":
                continue
            block_text = block.get("text")
            if isinstance(block_text, str):
                parts.append(block_text)
        text = "\n".join(parts)
    else:
        return None, None, None
    tags: dict[str, str] = {}
    for match in _NOTIFICATION_TAG.finditer(text):
        _ = tags.setdefault(match.group(1), match.group(2).strip())
    return tags.get("task-id"), tags.get("tool-use-id"), tags.get("status")


def _result_call_id(raw: Mapping[str, object]) -> str:
    message = raw.get("message")
    content = message.get("content") if is_object_dict(message) else None
    if is_object_list(content):
        for block in content:
            if is_object_dict(block) and block.get("type") == "tool_result":
                found = _opt_str(block.get("tool_use_id"))
                if found is not None:
                    return found
    return _opt_str(raw.get("sourceToolUseID")) or ""


@dataclass(slots=True)
class ClaudeLivenessTracker:
    """Incrementally observe background shells, async subagents, and completions."""

    _call_labels: dict[str, str] = field(default_factory=dict, init=False)
    _bg_commands: dict[str, _TrackedTask] = field(default_factory=dict, init=False)
    _bg_agents: dict[str, _TrackedTask] = field(default_factory=dict, init=False)
    _completed_tasks: dict[str, None] = field(default_factory=dict, init=False)

    def clear(self) -> None:
        self._call_labels.clear()
        self._bg_commands.clear()
        self._bg_agents.clear()
        self._completed_tasks.clear()

    def _mark_completed(self, task_id: str | None) -> None:
        if not task_id:
            return
        self._completed_tasks[task_id] = None
        while len(self._completed_tasks) > _MAX_COMPLETED_TASKS:
            del self._completed_tasks[next(iter(self._completed_tasks))]

    def _register_task(
        self,
        target: dict[str, _TrackedTask],
        item_id: str | None,
        call_id: str,
        *,
        fallback_label: str,
        ts: float | None,
    ) -> None:
        if item_id is None or item_id in self._completed_tasks or call_id in self._completed_tasks:
            return
        label = self._call_labels.get(call_id)
        target[item_id] = _TrackedTask(
            item_id=item_id,
            call_id=call_id,
            description=label or describe(fallback_label, limit=_LABEL_LIMIT),
            started_at=ts,
        )

    def _observe_assistant(self, raw: Mapping[str, object]) -> None:
        message = raw.get("message")
        content = message.get("content") if is_object_dict(message) else None
        if not is_object_list(content):
            return
        for block in content:
            if not is_object_dict(block) or block.get("type") != "tool_use":
                continue
            call_id = _opt_str(block.get("id"))
            name = _opt_str(block.get("name"))
            if call_id is not None and name is not None:
                self._call_labels[call_id] = _call_description(name, block.get("input"))

    def _observe_notification(self, raw: Mapping[str, object]) -> None:
        task_id, tool_use_id, status = _notification_ids(raw)
        if status is None or status.lower() not in _TERMINAL_TASK_STATUSES:
            return
        self._mark_completed(task_id)
        self._mark_completed(tool_use_id)
        for mapping in (self._bg_commands, self._bg_agents):
            for key, task in list(mapping.items()):
                if (task_id is not None and key == task_id) or (
                    tool_use_id is not None and task.call_id == tool_use_id
                ):
                    del mapping[key]

    def _observe_tool_result(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        result = raw.get("toolUseResult")
        if not is_object_dict(result):
            return
        effective_call = _result_call_id(raw)
        bg_task = _opt_str(result.get("backgroundTaskId"))
        if bg_task is not None:
            self._register_task(
                self._bg_commands,
                bg_task,
                effective_call,
                fallback_label=f"command ({bg_task})",
                ts=ts,
            )
        agent_id = _opt_str(result.get("agentId"))
        if result.get("isAsync") is True and agent_id is not None:
            self._register_task(
                self._bg_agents,
                agent_id,
                effective_call,
                fallback_label=f"sub-agent ({agent_id})",
                ts=ts,
            )

    def observe_row(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        row_type = raw.get("type")
        if row_type == "assistant":
            self._observe_assistant(raw)
            return
        if row_type != "user":
            return
        origin = raw.get("origin")
        if is_object_dict(origin) and origin.get("kind") == "task-notification":
            self._observe_notification(raw)
            return
        self._observe_tool_result(raw, ts=ts)

    def background_items(
        self, *, subagents_dir: Path | None, session_active: bool
    ) -> tuple[BridgeBackgroundItem, ...]:
        """Return currently active background commands and subagents.

        CLI-hosted background shells and async subagents cannot outlive the session
        process, so an unowned session on disk always reports no live background items.
        """
        if not session_active or (not self._bg_commands and not self._bg_agents):
            return ()
        metas = _read_subagent_metas(subagents_dir) if self._bg_agents else {}
        children_by_parent: dict[str, list[str]] = defaultdict(list)
        for meta in metas.values():
            if meta.parent_agent_id is not None:
                children_by_parent[meta.parent_agent_id].append(meta.agent_id)
        completed = frozenset(self._completed_tasks)
        items: list[BridgeBackgroundItem] = []
        for task in self._bg_commands.values():
            items.append(
                BridgeBackgroundItem(
                    kind="command",
                    item_id=task.item_id,
                    description=task.description,
                    started_at=task.started_at,
                    has_live_background=True,
                )
            )
        for agent_id, task in self._bg_agents.items():
            meta = metas.get(agent_id)
            if meta is not None and (meta.finished or meta.stopped_by_user):
                continue
            descendants = _count_active_descendants(agent_id, children_by_parent, metas, completed)
            items.append(
                BridgeBackgroundItem(
                    kind="agent",
                    item_id=agent_id,
                    description=meta.description if meta is not None else task.description,
                    started_at=task.started_at,
                    working=True,
                    has_live_background=True,
                    active_descendants_count=descendants,
                )
            )
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])
