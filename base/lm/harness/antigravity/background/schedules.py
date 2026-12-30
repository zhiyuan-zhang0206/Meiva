from collections.abc import Mapping, Sequence

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.wire.acp import PlannerRowCodec

SCHEDULE_TOOL = "schedule"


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


def parent_schedule_tasks(
    rows: Sequence[Mapping[str, object]],
) -> list[tuple[str, int, Mapping[str, object], str]]:
    """Return `(task_id, step_index, args, content)` for each running `schedule` launch row."""
    found: list[tuple[str, int, Mapping[str, object], str]] = []
    planner: Mapping[str, object] | None = None
    for row in rows:
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            planner = row
            continue
        if kind != "GENERIC" or planner is None:
            continue
        task = PlannerRowCodec.launched_command(dict(row))
        step = row.get("step_index")
        if task is None or type(step) is not int:
            continue
        call = _parent_call(planner, row)
        if call is None or call.get("name") != SCHEDULE_TOOL:
            continue
        args = call.get("args")
        content = row.get("content")
        found.append(
            (
                task,
                step,
                dict(args) if is_object_dict(args) else {},
                content if isinstance(content, str) else "",
            )
        )
    return found
