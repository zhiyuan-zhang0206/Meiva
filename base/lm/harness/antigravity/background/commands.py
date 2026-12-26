from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_sequence
from base.lm.harness.antigravity.wire.acp import (
    PlannerRowCodec,
    UnrecognisedError,
    classify_system_message,
)
from base.lm.harness.session import BackgroundItem, BackgroundKind, describe

# meiva:link base/lm/harness/antigravity/docs/antigravity.md
RUN_COMMAND_TOOL = "run_command"
MANAGE_TASK_TOOL = "manage_task"
BACKGROUND_COMMAND_TTL_SECONDS = 7200.0
DAEMON_COMMAND_TTL_SECONDS = 24 * 3600.0
_CLOSED_REMEMBERED = 256
_DESCRIPTION_LIMIT = 120

_BACKGROUND_TASK_RE = re.compile(
    r"\ATool is running as a background task with task id:\s*([^\s\"']+)(?:\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_TASK_DESCRIPTION_RE = re.compile(r"^Task Description:\s*(.+)$", re.MULTILINE)
_TASK_CANCELLED_RE = re.compile(r'Task\s+"([^"]+)"\s+cancelled\.', re.IGNORECASE)
_TASK_HEADER_RE = re.compile(r"^Task:\s*(\S+)$", re.MULTILINE)
_STATUS_HEADER_RE = re.compile(r"^Status:\s*(\S+)$", re.MULTILINE)
_FINISHED_NOTICE_RE = re.compile(r'\ATask id "([^"]+)" (?:finished|was canceled)\b')
_COMMAND_EXIT_RE = re.compile(r"^Command exited with code (-?[0-9]{1,10})\.\r?$", re.MULTILINE)
_COMMAND_OUTPUT_RE = re.compile(r"^Command output:\r?$", re.MULTILINE)
_STILL_RUNNING_RE = re.compile(
    r"\ABackground command is still running after [^:]+:\s*(.*)", re.DOTALL
)
_NO_TASKS_RE = re.compile(r"no background tasks are currently running", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class TrackedCommand:
    task_id: str
    description: str
    is_daemon: bool
    until: float
    started_at: float | None = None


@dataclass(frozen=True, slots=True)
class _PendingCommandCall:
    tool_use_id: str
    name: str
    params: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class BackgroundCommands:
    calls: tuple[_PendingCommandCall, ...] = ()
    commands: tuple[TrackedCommand, ...] = ()
    closed_task_ids: tuple[str, ...] = ()
    command_ttl_seconds: float = BACKGROUND_COMMAND_TTL_SECONDS
    daemon_ttl_seconds: float = DAEMON_COMMAND_TTL_SECONDS

    def cleared(self) -> BackgroundCommands:
        return BackgroundCommands(
            command_ttl_seconds=self.command_ttl_seconds,
            daemon_ttl_seconds=self.daemon_ttl_seconds,
        )

    def observe_tool(self, event: ToolUse | ToolResult, *, now: float) -> BackgroundCommands:
        if isinstance(event, ToolUse):
            return self.tool_used(event.tool_use_id, event.name, event.tool_input)
        return self.tool_returned(
            event.tool_use_id, is_error=event.is_error, now=now, content=event.content
        )

    def tool_used(
        self, tool_use_id: str, name: str, params: Mapping[str, object]
    ) -> BackgroundCommands:
        if name not in (RUN_COMMAND_TOOL, MANAGE_TASK_TOOL):
            return self
        rest = tuple(call for call in self.calls if call.tool_use_id != tool_use_id)
        return replace(self, calls=(*rest, _PendingCommandCall(tool_use_id, name, dict(params))))

    def tool_returned(
        self, tool_use_id: str, *, is_error: bool, now: float, content: str = ""
    ) -> BackgroundCommands:
        call = next((entry for entry in self.calls if entry.tool_use_id == tool_use_id), None)
        if call is None:
            return self
        state = replace(
            self, calls=tuple(entry for entry in self.calls if entry.tool_use_id != tool_use_id)
        )
        if is_error:
            return state
        if call.name == RUN_COMMAND_TOOL:
            return state._finish_run_command(call.params, content, now=now)
        return state._finish_manage_task(call.params, content, now=now)

    def observe_launched(
        self, task_id: str, params: Mapping[str, object], content: str, *, now: float
    ) -> BackgroundCommands:
        if not task_id or task_id in self.closed_task_ids:
            return self
        if any(cmd.task_id == task_id for cmd in self.commands):
            return self
        is_daemon = _is_daemon(params)
        description = _command_description(params, content, task_id, is_daemon=is_daemon)
        return self._upsert(
            TrackedCommand(
                task_id=task_id,
                description=description,
                is_daemon=is_daemon,
                until=now + self._ttl(is_daemon=is_daemon),
                started_at=now,
            )
        )

    def observe_notice(self, sender: str, prompt: str, *, now: float) -> BackgroundCommands:
        if (finished := _FINISHED_NOTICE_RE.match(prompt)) is not None:
            return self._close_ids({sender, finished.group(1)})
        if (running := _STILL_RUNNING_RE.match(prompt)) is not None:
            if sender in self.closed_task_ids:
                return self
            existing = self._by_id(sender)
            if existing is not None:
                return self._upsert(
                    replace(existing, until=now + self._ttl(is_daemon=existing.is_daemon))
                )
            text = running.group(1).strip()
            description = describe(text or sender, limit=_DESCRIPTION_LIMIT)
            return self._upsert(
                TrackedCommand(
                    task_id=sender,
                    description=description,
                    is_daemon=False,
                    until=now + self.command_ttl_seconds,
                    started_at=now,
                )
            )
        return self

    def close_task(self, task_id: str) -> BackgroundCommands:
        return self._close_ids({task_id}) if task_id else self

    def prune(self, now: float) -> BackgroundCommands:
        kept = tuple(cmd for cmd in self.commands if cmd.until > now)
        return self if len(kept) == len(self.commands) else replace(self, commands=kept)

    def pending_at(self, now: float) -> tuple[BackgroundItem, ...]:
        return tuple(
            BackgroundItem(
                BackgroundKind.COMMAND,
                cmd.description,
                until=cmd.until,
                item_id=cmd.task_id,
                started_at=cmd.started_at,
            )
            for cmd in self.commands
            if cmd.until > now
        )

    def _finish_run_command(
        self, params: Mapping[str, object], content: str, *, now: float
    ) -> BackgroundCommands:
        task_id = _extract_launched_task_id(content)
        if task_id is None:
            return self
        if task_id in self.closed_task_ids:
            return self
        existing = self._by_id(task_id)
        is_daemon = _is_daemon(params)
        description = _command_description(params, content, task_id, is_daemon=is_daemon)
        return self._upsert(
            TrackedCommand(
                task_id=task_id,
                description=description,
                is_daemon=is_daemon,
                until=now + self._ttl(is_daemon=is_daemon),
                started_at=(
                    existing.started_at
                    if existing is not None and existing.started_at is not None
                    else now
                ),
            )
        )

    def _finish_manage_task(
        self, params: Mapping[str, object], content: str, *, now: float
    ) -> BackgroundCommands:
        action = _param_str(params, "action").lower()
        if action == "kill":
            task_id = _param_str(params, "taskid") or _extract_cancelled_task(content)
            return self._close_ids({task_id}) if task_id else self
        if action == "status":
            return self._reconcile_status(params, content, now=now)
        if action == "list":
            return self._reconcile_list(content, now=now)
        return self

    def _reconcile_status(
        self, params: Mapping[str, object], content: str, *, now: float
    ) -> BackgroundCommands:
        body = _strip_stamps(content)
        task_match = _TASK_HEADER_RE.search(body)
        status_match = _STATUS_HEADER_RE.search(body)
        if status_match is None:
            return self
        task_id = task_match.group(1) if task_match else _param_str(params, "taskid")
        if not task_id:
            return self
        status = status_match.group(1).upper()
        if status == "RUNNING":
            existing = self._by_id(task_id)
            if existing is None:
                return self
            return self._upsert(
                replace(existing, until=now + self._ttl(is_daemon=existing.is_daemon))
            )
        return self._close_ids({task_id})

    def _reconcile_list(self, content: str, *, now: float) -> BackgroundCommands:
        body = _strip_stamps(content)
        if _NO_TASKS_RE.search(body):
            return self._close_ids({cmd.task_id for cmd in self.commands})
        parsed = _parse_json_list(body)
        if parsed is None:
            return self
        existing_map = {cmd.task_id: cmd for cmd in self.commands}
        present_ids, updated = self._collect_list_entries(parsed, existing_map, now=now)
        gone = {cmd.task_id for cmd in self.commands if cmd.task_id not in present_ids}
        closed = self._remember_closed(gone) if gone else self.closed_task_ids
        ordered = tuple(updated.values())
        if ordered == self.commands and closed == self.closed_task_ids:
            return self
        return replace(self, commands=ordered, closed_task_ids=closed)

    def _collect_list_entries(
        self,
        parsed: Sequence[object],
        existing_map: Mapping[str, TrackedCommand],
        *,
        now: float,
    ) -> tuple[set[str], dict[str, TrackedCommand]]:
        present_ids: set[str] = set()
        updated: dict[str, TrackedCommand] = {}
        for entry in parsed:
            task_id, tracked = self._parse_list_entry(entry, existing_map, now=now)
            if task_id is not None:
                present_ids.add(task_id)
            if task_id is not None and tracked is not None:
                updated[task_id] = tracked
        return present_ids, updated

    def _parse_list_entry(
        self, entry: object, existing_map: Mapping[str, TrackedCommand], *, now: float
    ) -> tuple[str | None, TrackedCommand | None]:
        if not is_object_dict(entry):
            return None, None
        task_id = entry.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            return None, None
        tool_name = entry.get("toolName")
        existing = existing_map.get(task_id)
        if tool_name != RUN_COMMAND_TOOL and not (tool_name is None and existing is not None):
            return task_id, None
        if existing is not None:
            return task_id, replace(existing, until=now + self._ttl(is_daemon=existing.is_daemon))
        desc = _format_command_label(
            _nonempty_str(entry.get("toolSummary")),
            _nonempty_str(entry.get("description")),
            task_id,
            is_daemon=False,
        )
        return task_id, TrackedCommand(
            task_id=task_id,
            description=desc,
            is_daemon=False,
            until=now + self.command_ttl_seconds,
            started_at=now,
        )

    def _by_id(self, task_id: str) -> TrackedCommand | None:
        return next((cmd for cmd in self.commands if cmd.task_id == task_id), None)

    def _ttl(self, *, is_daemon: bool) -> float:
        return self.daemon_ttl_seconds if is_daemon else self.command_ttl_seconds

    def _upsert(self, item: TrackedCommand) -> BackgroundCommands:
        rest = tuple(cmd for cmd in self.commands if cmd.task_id != item.task_id)
        return replace(self, commands=(*rest, item))

    def _close_ids(self, task_ids: set[str]) -> BackgroundCommands:
        targets = {tid for tid in task_ids if tid}
        if not targets:
            return self
        kept = tuple(cmd for cmd in self.commands if cmd.task_id not in targets)
        closed = self._remember_closed(targets)
        if len(kept) == len(self.commands) and closed == self.closed_task_ids:
            return self
        return replace(self, commands=kept, closed_task_ids=closed)

    def _remember_closed(self, task_ids: set[str]) -> tuple[str, ...]:
        rest = tuple(tid for tid in self.closed_task_ids if tid not in task_ids)
        return (*rest, *sorted(task_ids))[-_CLOSED_REMEMBERED:]


def parent_background_commands(
    rows: Sequence[Mapping[str, object]],
) -> Iterator[tuple[str, Mapping[str, object], str]]:
    planner: Mapping[str, object] | None = None
    for row in rows:
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            planner = row
            continue
        if kind != "GENERIC" or planner is None:
            continue
        launch = _background_launch(planner, row)
        if launch is None:
            continue
        task_id, call = launch
        args = call.get("args")
        content = row.get("content")
        yield (
            task_id,
            dict(args) if is_object_dict(args) else {},
            content if isinstance(content, str) else "",
        )


def _native_command_completion(content: str) -> tuple[str, bool | None, str] | None:
    try:
        notice = classify_system_message(content, exact_envelope=True)
    except UnrecognisedError:
        return None
    if notice is None:
        return None
    heading, _, result = notice.text.partition("\n")
    if heading.rstrip("\r") != f'Task id "{notice.sender}" finished with result:':
        return None
    sections = _COMMAND_OUTPUT_RE.split(result, maxsplit=1)
    metadata = sections[0].strip()
    if len(sections) == 1:
        match = _COMMAND_EXIT_RE.fullmatch(metadata)
    else:
        exits = list(_COMMAND_EXIT_RE.finditer(metadata))
        match = exits[0] if len(exits) == 1 and exits[0].end() == len(metadata) else None
    succeeded = int(match.group(1)) == 0 if match is not None else None
    return notice.sender, succeeded, result.strip()


def sealed_command_completions(
    rows: Sequence[Mapping[str, object]], attributed_planners: Collection[int], session_id: str
) -> dict[int, tuple[bool, str]]:
    launched: dict[str, list[tuple[int, int, bool]]] = {}
    notices: dict[str, list[tuple[int, bool | None, str]]] = {}
    planner: Mapping[str, object] | None = None
    attributed = False
    for index, row in enumerate(rows):
        kind, source, status = row.get("type"), row.get("source"), row.get("status")
        if kind == "PLANNER_RESPONSE":
            planner, attributed = row, index in attributed_planners
        elif kind == "GENERIC" and planner is not None:
            step = row.get("step_index")
            if type(step) is int and (launch := _background_launch(planner, row)) is not None:
                task, _ = launch
                if task == f"{session_id}/task-{step}":
                    launched.setdefault(task, []).append((index, step, attributed))
        elif (kind, source, status) == ("SYSTEM_MESSAGE", "SYSTEM", "DONE"):
            content = row.get("content")
            if isinstance(content, str) and (notice := _native_command_completion(content)):
                task, succeeded, result = notice
                notices.setdefault(task, []).append((index, succeeded, result))
    return _unique_sealed_completions(launched, notices, _unique_command_slots(rows))


def _unique_command_slots(rows: Sequence[Mapping[str, object]]) -> set[int]:
    planned: Counter[int] = Counter()
    for row in rows:
        kind, step = row.get("type"), row.get("step_index")
        if type(step) is not int:
            continue
        if kind == "PLANNER_RESPONSE" and is_object_list(calls := row.get("tool_calls")):
            planned.update(range(step + 1, step + 1 + len(calls)))
    return {step for step, count in planned.items() if count == 1}


def _unique_sealed_completions(
    launched: Mapping[str, list[tuple[int, int, bool]]],
    notices: Mapping[str, list[tuple[int, bool | None, str]]],
    unique_slots: set[int],
) -> dict[int, tuple[bool, str]]:
    settled: dict[int, tuple[bool, str]] = {}
    for task, matches in launched.items():
        match matches, notices.get(task):
            case ([(start, step, True)], [(end, bool() as succeeded, result)]):
                if end > start and step in unique_slots:
                    settled[start] = succeeded, result
            case _:
                continue
    return settled


def _background_launch(
    planner: Mapping[str, object], row: Mapping[str, object]
) -> tuple[str, Mapping[str, object]] | None:
    task = PlannerRowCodec.launched_command(dict(row))
    if task is None:
        return None
    call = _parent_call(planner, row)
    return (task, call) if call is not None and call.get("name") == RUN_COMMAND_TOOL else None


def parent_completed_commands(
    rows: Sequence[Mapping[str, object]],
    announced: Collection[str],
) -> Iterator[str]:
    if not announced:
        return
    planner: Mapping[str, object] | None = None
    for row in rows:
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            planner = row
            continue
        if kind != "GENERIC" or planner is None or row.get("status") == "RUNNING":
            continue
        step = row.get("step_index")
        if type(step) is not int:
            continue
        call = _parent_call(planner, row)
        if call is None or call.get("name") != RUN_COMMAND_TOOL:
            continue
        content = row.get("content")
        if isinstance(content, str) and _extract_launched_task_id(content) is not None:
            continue
        suffix = f"/task-{step}"
        for task_id in announced:
            if task_id.endswith(suffix):
                yield task_id


def _extract_launched_task_id(content: str) -> str | None:
    match = _BACKGROUND_TASK_RE.match(_strip_stamps(content))
    return match.group(1) if match is not None else None


def _parent_call(
    planner: Mapping[str, object], result: Mapping[str, object]
) -> Mapping[str, object] | None:
    calls = planner.get("tool_calls")
    start, end = planner.get("step_index"), result.get("step_index")
    if type(start) is not int or type(end) is not int or not is_object_list(calls):
        return None
    offset = end - start - 1
    if not 0 <= offset < len(calls):
        return None
    call = calls[offset]
    return call if is_object_dict(call) else None


def _command_description(
    params: Mapping[str, object], content: str, task_id: str, *, is_daemon: bool
) -> str:
    summary = _param_str(params, "toolsummary")
    command = _param_str(params, "commandline")
    if not command:
        desc_match = _TASK_DESCRIPTION_RE.search(content)
        if desc_match is not None:
            command = desc_match.group(1).strip()
    return _format_command_label(summary, command, task_id, is_daemon=is_daemon)


def _format_command_label(summary: str, command: str, task_id: str, *, is_daemon: bool) -> str:
    body = f"{summary}: {command}" if summary and command else summary or command or task_id
    prefix = "[daemon] " if is_daemon else ""
    return describe(f"{prefix}{body}", limit=_DESCRIPTION_LIMIT)


def _is_daemon(params: Mapping[str, object]) -> bool:
    for key, value in params.items():
        if key.lower() != "isdaemon":
            continue
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() == "true"
    return False


def _param_str(params: Mapping[str, object], lower_name: str) -> str:
    for key, value in params.items():
        if key.lower() != lower_name or not isinstance(value, str):
            continue
        stripped = value.strip()
        if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
            try:
                decoded = object_sequence([json.loads(stripped)])[0]
            except ValueError:
                return stripped
            if isinstance(decoded, str):
                return decoded.strip()
        return stripped
    return ""


def _nonempty_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _extract_cancelled_task(content: str) -> str:
    match = _TASK_CANCELLED_RE.search(content)
    return match.group(1) if match else ""


def _strip_stamps(content: str) -> str:
    lines = content.splitlines()
    start = 0
    while start < len(lines) and lines[start].startswith(("Created At:", "Completed At:")):
        start += 1
    return "\n".join(lines[start:]).strip()


def _parse_json_list(body: str) -> list[object] | None:
    start = body.find("[")
    if start == -1:
        return None
    try:
        raw = object_sequence(json.JSONDecoder().raw_decode(body[start:]))[0]
    except ValueError:
        return None
    return raw if is_object_list(raw) else None
