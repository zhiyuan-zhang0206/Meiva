from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.wire.acp import (
    PlannerRowCodec,
    UnrecognisedError,
    classify_system_message,
)

# meiva:link base/lm/harness/antigravity/docs/antigravity.md
RUN_COMMAND_TOOL = "run_command"
MANAGE_TASK_TOOL = "manage_task"
_COMMAND_EXIT_RE = re.compile(r"^Command exited with code (-?[0-9]{1,10})\.\r?$", re.MULTILINE)
_COMMAND_OUTPUT_RE = re.compile(r"^Command output:\r?$", re.MULTILINE)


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


def background_command_evidence(
    rows: Sequence[Mapping[str, object]], attributed_planners: Collection[int], session_id: str
) -> dict[int, tuple[bool, str] | None]:
    """Index attributable background launches, with an exit result when this span proves one."""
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
    return _unique_command_evidence(launched, notices, _unique_command_slots(rows))


def _unique_command_slots(rows: Sequence[Mapping[str, object]]) -> set[int]:
    planned: Counter[int] = Counter()
    for row in rows:
        kind, step = row.get("type"), row.get("step_index")
        if type(step) is not int:
            continue
        if kind == "PLANNER_RESPONSE" and is_object_list(calls := row.get("tool_calls")):
            planned.update(range(step + 1, step + 1 + len(calls)))
    return {step for step, count in planned.items() if count == 1}


def _unique_command_evidence(
    launched: Mapping[str, list[tuple[int, int, bool]]],
    notices: Mapping[str, list[tuple[int, bool | None, str]]],
    unique_slots: set[int],
) -> dict[int, tuple[bool, str] | None]:
    evidence: dict[int, tuple[bool, str] | None] = {}
    for task, matches in launched.items():
        if len(matches) != 1:
            continue
        start, step, attributed = matches[0]
        if not attributed or step not in unique_slots:
            continue
        match notices.get(task):
            case [(end, bool() as succeeded, result)] if end > start:
                evidence[start] = succeeded, result
            case _:
                evidence[start] = None
    return evidence


def _background_launch(
    planner: Mapping[str, object], row: Mapping[str, object]
) -> tuple[str, Mapping[str, object]] | None:
    task = PlannerRowCodec.launched_command(dict(row))
    if task is None:
        return None
    call = _parent_call(planner, row)
    return (task, call) if call is not None and call.get("name") == RUN_COMMAND_TOOL else None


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
