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
_NOTIFICATION = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)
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


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not is_object_list(content):
        return ""
    return "\n".join(
        text
        for block in content
        if is_object_dict(block)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
    )


def _notification_text(raw: Mapping[str, object]) -> str:
    """The completion notices of a row. Claude Code writes one as a user row when the session was
    idle, and as a queue entry and a `queued_command` attachment when a turn was running."""
    match raw.get("type"):
        case "user":
            origin, message = raw.get("origin"), raw.get("message")
            if is_object_dict(origin) and origin.get("kind") == "task-notification":
                return _content_text(message.get("content")) if is_object_dict(message) else ""
        case "attachment":
            attached = raw.get("attachment")
            if is_object_dict(attached) and attached.get("commandMode") == "task-notification":
                return _content_text(attached.get("prompt"))
        case "queue-operation":
            text = _content_text(raw.get("content"))
            if raw.get("operation") == "enqueue" and text.startswith("<task-notification>"):
                return text
        case _:
            pass
    return ""


def _finished_ids(text: str) -> list[str]:
    """The task and tool-use ids of every notice in `text` that reports an ended task."""
    found: list[str] = []
    for block in _NOTIFICATION.finditer(text):
        tags: dict[str, str] = {}
        for match in _NOTIFICATION_TAG.finditer(block.group(1)):
            _ = tags.setdefault(match.group(1), match.group(2).strip())
        if tags.get("status", "").lower() in _TERMINAL_TASK_STATUSES:
            found.extend(tags[key] for key in ("task-id", "tool-use-id") if key in tags)
    return found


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

    def _mark_completed(self, task_id: str) -> None:
        self._completed_tasks[task_id] = None
        while len(self._completed_tasks) > _MAX_COMPLETED_TASKS:
            del self._completed_tasks[next(iter(self._completed_tasks))]

    def _task(
        self, item_id: str, call_id: str, *, fallback_label: str, ts: float | None
    ) -> _TrackedTask:
        label = self._call_labels.get(call_id)
        return _TrackedTask(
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

    def _finish_agents(self, finished: list[str]) -> None:
        for ident in finished:
            self._mark_completed(ident)
        for agent_id, task in list(self._bg_agents.items()):
            if agent_id in finished or task.call_id in finished:
                del self._bg_agents[agent_id]

    def _observe_tool_result(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        result = raw.get("toolUseResult")
        if not is_object_dict(result):
            return
        call = _result_call_id(raw)
        command = _opt_str(result.get("backgroundTaskId"))
        if command is not None:
            self._bg_commands[command] = self._task(
                command, call, fallback_label=f"command ({command})", ts=ts
            )
        # A message to a finished sub-agent starts it again.
        resumed = _opt_str(result.get("resumedAgentId"))
        agent_id = resumed or _opt_str(result.get("agentId"))
        if agent_id is None or (resumed is None and result.get("isAsync") is not True):
            return
        if resumed is not None:
            _ = self._completed_tasks.pop(resumed, None)
        if agent_id not in self._completed_tasks and call not in self._completed_tasks:
            self._bg_agents[agent_id] = self._task(
                agent_id, call, fallback_label=f"sub-agent ({agent_id})", ts=ts
            )

    def observe_row(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        text = _notification_text(raw)
        if text:
            self._finish_agents(_finished_ids(text))
        elif raw.get("type") == "assistant":
            self._observe_assistant(raw)
        elif raw.get("type") == "user":
            self._observe_tool_result(raw, ts=ts)

    def has_commands(self) -> bool:
        return bool(self._bg_commands)

    def background_items(
        self,
        *,
        subagents_dir: Path | None,
        session_active: bool,
        running_commands: frozenset[str],
        agents_since: float | None,
    ) -> tuple[BridgeBackgroundItem, ...]:
        """Return currently active background commands and subagents.

        CLI-hosted background shells and async subagents cannot outlive the session
        process, so an unowned session on disk always reports no live background items.
        A command runs while `running_commands` holds its id. A sub-agent lives inside the
        session process, so the record decides, and one started before `agents_since`, when
        the oldest owning process began, ended with an earlier process.
        """
        if not session_active or (not self._bg_commands and not self._bg_agents):
            return ()
        items = [
            *self._command_items(running_commands),
            *self._agent_items(subagents_dir, agents_since),
        ]
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])

    def _command_items(self, running: frozenset[str]) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="command",
                item_id=task.item_id,
                description=task.description,
                started_at=task.started_at,
                has_live_background=True,
            )
            for task in self._bg_commands.values()
            if task.item_id in running
        ]

    def _agent_items(
        self, subagents_dir: Path | None, since: float | None
    ) -> list[BridgeBackgroundItem]:
        metas = _read_subagent_metas(subagents_dir) if self._bg_agents else {}
        children_by_parent: dict[str, list[str]] = defaultdict(list)
        for meta in metas.values():
            if meta.parent_agent_id is not None:
                children_by_parent[meta.parent_agent_id].append(meta.agent_id)
        completed = frozenset(self._completed_tasks)
        items: list[BridgeBackgroundItem] = []
        for agent_id, task in self._bg_agents.items():
            meta = metas.get(agent_id)
            earlier = since is not None and task.started_at is not None and task.started_at < since
            if earlier or (meta is not None and (meta.finished or meta.stopped_by_user)):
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
        return items
