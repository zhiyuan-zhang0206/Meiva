from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from base.api_contracts.runtime.agent.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.trajectory_fields import (
    AgentMessage,
    ScheduleResult,
    StepToolCall,
    TaskDetails,
    cascade_parent,
    invoked_subagents,
    object_field,
)
from base.lm.harness.antigravity.wire.app_state import non_empty_str


# meiva:note
# Top-level IDLE can coexist with live steps, including a timed schedule that keeps the
# ACP prompt open. The snapshot keeps both levels for callers deciding whether work is done.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
class AgyInterfaceError(RuntimeError):
    pass


class UnknownRunStatusError(AgyInterfaceError):
    """The provider reported a run status outside the known RunStatus enum."""


class RunStatus(StrEnum):
    RUNNING = "running"
    CANCELING = "canceling"
    IDLE = "idle"

    @classmethod
    def from_wire(cls, raw_status: object, *, source: str) -> RunStatus:
        status = _STATUS.get(raw_status) if isinstance(raw_status, str) else None
        if status is None:
            raise UnknownRunStatusError(f"{source} returned an unknown status {raw_status!r}")
        return status

    @staticmethod
    def summary_is_running(summary: object) -> bool:
        return _normalized_summary_status(summary) in _RUNNING_SUMMARY_STATUSES

    @staticmethod
    def summary_is_waiting_for_dependents(summary: object) -> bool:
        return _normalized_summary_status(summary) in _WAITING_SUMMARY_STATUSES


_STATUS = {
    "CASCADE_RUN_STATUS_RUNNING": RunStatus.RUNNING,
    "CASCADE_RUN_STATUS_CANCELING": RunStatus.CANCELING,
    "CASCADE_RUN_STATUS_IDLE": RunStatus.IDLE,
}

_LIVE_STEP_STATUSES = frozenset(
    {
        "CORTEX_STEP_STATUS_RUNNING",
        "CORTEX_STEP_STATUS_GENERATING",
    }
)
_RUNNING_SUMMARY_STATUSES = frozenset(
    {
        "CASCADE_RUN_STATUS_RUNNING",
        "RUNNING",
        "CASCADE_RUN_STATUS_CANCELING",
        "CANCELING",
    }
)
_WAITING_SUMMARY_STATUSES = frozenset(
    {
        "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
        "WAITING_FOR_DEPENDENTS",
    }
)


@dataclass(frozen=True, slots=True)
class TrajectoryStep:
    index: int
    kind: str
    status: str
    client_message_id: str | None
    error: str | None = None
    task: TaskDetails | None = None
    tool_call: StepToolCall | None = None
    schedule: ScheduleResult | None = None
    command_line: str | None = None
    exit_code: int | None = None
    subagent_ids: tuple[str, ...] = ()
    agent_message: AgentMessage | None = None

    @property
    def backgrounded(self) -> bool:
        return self.task is not None and (
            self.task.moved_to_background_at is not None or self.schedule is not None
        )

    @property
    def armed_timer(self) -> bool:
        schedule = self.schedule
        return (
            live_step_status(self.status)
            and self.task is not None
            and schedule is not None
            and schedule.mode == "timer"
            and schedule.fire_time is not None
            and schedule.outcome is None
        )


@dataclass(frozen=True, slots=True)
class Trajectory:
    status: RunStatus
    num_steps: int
    steps: tuple[TrajectoryStep, ...]

    def is_live(self) -> bool:
        return self.status is not RunStatus.IDLE or self.has_live_steps()

    def has_live_steps(self) -> bool:
        return any(live_step_status(step.status) for step in self.steps)


def trajectory_summaries(payload: Mapping[str, object]) -> dict[str, object]:
    summaries = payload.get("trajectorySummaries", {})
    if not is_object_dict(summaries):
        raise AgyInterfaceError("GetAllCascadeTrajectories returned invalid trajectorySummaries")
    return summaries


def _normalized_summary_status(summary: object) -> str:
    if not is_object_dict(summary):
        return ""
    raw = summary.get("status")
    return raw.strip().upper() if isinstance(raw, str) else ""


def _children_index(summaries: Mapping[str, object]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for candidate, summary in summaries.items():
        if candidate and (owner := cascade_parent(summary)) is not None:
            children[owner].append(candidate)
    return children


def _descendant_ids_from_children(
    children: Mapping[str, list[str]], parent: str
) -> tuple[str, ...]:
    seen: set[str] = {parent}
    queue: deque[str] = deque(children.get(parent, ()))
    descendants: list[str] = []
    while queue:
        candidate = queue.popleft()
        if candidate in seen:
            continue
        seen.add(candidate)
        descendants.append(candidate)
        queue.extend(children.get(candidate, ()))
    return tuple(descendants)


def descendant_cascade_ids(summaries: Mapping[str, object], parent: str) -> tuple[str, ...]:
    """Return all non-killed descendant cascade IDs below ``parent`` in BFS order."""
    return _descendant_ids_from_children(_children_index(summaries), parent)


def descendant_liveness(
    summaries: Mapping[str, object],
    parent: str,
    *,
    extra_working: Collection[str] = (),
    extra_schedules: Collection[str] = (),
    extra_backgrounds: Collection[str] = (),
) -> dict[str, DerivedLiveness]:
    children = _children_index(summaries)
    descendants = _descendant_ids_from_children(children, parent)
    descendant_set = set(descendants)
    working_set = set(extra_working)
    schedule_set = set(extra_schedules)
    background_set = set(extra_backgrounds)
    nodes: dict[str, NodeActivityFacts[str]] = {
        cid: NodeActivityFacts(
            agent_id=cid,
            reachable=True,
            working=RunStatus.summary_is_running(summaries.get(cid)) or cid in working_set,
            schedules=int(cid in schedule_set),
            shells=int(cid in background_set),
            children=tuple(child for child in children.get(cid, ()) if child in descendant_set),
        )
        for cid in descendants
    }
    derived = derive_liveness_graph(nodes)
    # WAITING_FOR_DEPENDENTS denotes live dependent work even when no child, schedule, or
    # background command was observed separately; mark only otherwise-inactive waiting nodes
    # so ancestors never inherit a spurious background flag alongside real descendants.
    waiting_fallback = [
        cid
        for cid in descendants
        if not derived[cid].active
        and RunStatus.summary_is_waiting_for_dependents(summaries.get(cid))
    ]
    if waiting_fallback:
        for cid in waiting_fallback:
            nodes[cid] = replace(nodes[cid], background=True)
        derived = derive_liveness_graph(nodes)
    return derived


def live_step_status(status: object) -> bool:
    return isinstance(status, str) and status in _LIVE_STEP_STATUSES


def _step_error(entry: Mapping[str, object]) -> str | None:
    message = entry.get("errorMessage")
    error = message.get("error") if is_object_dict(message) else None
    text = error.get("shortError") if is_object_dict(error) else None
    return text.strip() or None if isinstance(text, str) else None


def parse_trajectory(payload: Mapping[str, object]) -> Trajectory:
    status = RunStatus.from_wire(payload.get("status"), source="GetCascadeTrajectory")
    # meiva:note
    # The server's JSON omits a zero-valued field: a conversation that has no step yet answers with
    # neither `numTotalSteps` nor `trajectory.steps` (recorded on agy 1.5.5 right after `init`). An
    # absent count is therefore zero, and an absent step list is empty only when the count is zero.
    total = payload.get("numTotalSteps", 0)
    if isinstance(total, bool) or not isinstance(total, int):
        raise AgyInterfaceError("GetCascadeTrajectory returned a non-integer numTotalSteps")
    trajectory = payload.get("trajectory")
    raw_steps = (
        trajectory.get("steps", [] if total == 0 else None) if is_object_dict(trajectory) else None
    )
    if not is_object_list(raw_steps):
        raise AgyInterfaceError("GetCascadeTrajectory returned no trajectory.steps list")
    steps = tuple(_step(index, entry) for index, entry in enumerate(_listed(raw_steps)))
    return Trajectory(status=status, num_steps=total, steps=steps)


def parse_trajectory_steps(payload: Mapping[str, object]) -> tuple[TrajectoryStep, ...]:
    raw_steps = payload.get("steps", [])
    if not is_object_list(raw_steps):
        raise AgyInterfaceError("GetCascadeTrajectorySteps returned invalid steps")
    return tuple(_step(index, entry) for index, entry in enumerate(_listed(raw_steps)))


def _listed(value: object) -> list[object]:
    return value if is_object_list(value) else []


def _step(index: int, entry: object) -> TrajectoryStep:
    if not is_object_dict(entry):
        raise AgyInterfaceError(f"trajectory step {index} is not an object")
    kind = entry.get("type")
    status = entry.get("status")
    user_input = entry.get("userInput")
    client_id = user_input.get("clientMessageId") if is_object_dict(user_input) else None
    generic = object_field(entry, "generic")
    command = object_field(entry, "runCommand")
    exit_code = command.get("exitCode")
    return TrajectoryStep(
        index=index,
        kind=kind if isinstance(kind, str) else "",
        status=status if isinstance(status, str) else "",
        client_message_id=client_id if isinstance(client_id, str) and client_id else None,
        error=_step_error(entry),
        task=TaskDetails.from_step(entry),
        tool_call=StepToolCall.from_step(entry),
        schedule=ScheduleResult.from_generic(generic),
        command_line=non_empty_str(command.get("commandLine"))
        or non_empty_str(object_field(generic, "args").get("CommandLine")),
        exit_code=exit_code if type(exit_code) is int else None,
        subagent_ids=invoked_subagents(entry),
        agent_message=AgentMessage.from_step(entry),
    )
