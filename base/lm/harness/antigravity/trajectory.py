from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from heapq import nlargest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.timing import duration_ms, timing_key


# meiva:note
# What `GetCascadeTrajectory` says about a conversation, decoded and checked. The method is not a
# public interface (agy 1.5.5): its answer is `{trajectory: {steps: [...]}, status, numTotalSteps}` with
# `status` one of `CASCADE_RUN_STATUS_RUNNING` / `CASCADE_RUN_STATUS_IDLE`. Agy 1.5.9 can report top-level
# IDLE while a child step remains live, so both levels are preserved and IDLE is never treated as an
# outer-turn terminal signal. A reply of any other shape is an `AgyInterfaceError`; an unknown status
# is an `UnknownRunStatusError` so status readers can fail fast only on that enum.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
class AgyInterfaceError(RuntimeError):
    pass


class UnknownRunStatusError(AgyInterfaceError):
    """The provider reported a run status outside the known RunStatus enum."""


class RunStatus(StrEnum):
    RUNNING = "running"
    IDLE = "idle"

    @classmethod
    def from_wire(cls, raw_status: object, *, source: str) -> RunStatus:
        status = _STATUS.get(raw_status) if isinstance(raw_status, str) else None
        if status is None:
            raise UnknownRunStatusError(f"{source} returned an unknown status {raw_status!r}")
        return status

    @staticmethod
    def summary_is_active(raw_status: object) -> bool:
        return (
            isinstance(raw_status, str) and raw_status.strip().upper() in _ACTIVE_SUMMARY_STATUSES
        )


_STATUS = {
    "CASCADE_RUN_STATUS_RUNNING": RunStatus.RUNNING,
    "CASCADE_RUN_STATUS_IDLE": RunStatus.IDLE,
}

_LIVE_STEP_STATUSES = frozenset(
    {
        "CORTEX_STEP_STATUS_RUNNING",
        "CORTEX_STEP_STATUS_GENERATING",
    }
)
_ACTIVE_SUMMARY_STATUSES = frozenset(
    {
        "CASCADE_RUN_STATUS_RUNNING",
        "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
        "RUNNING",
        "WAITING_FOR_DEPENDENTS",
    }
)
_PLANNER_STEP_KIND = "CORTEX_STEP_TYPE_PLANNER_RESPONSE"


@dataclass(frozen=True, slots=True)
class DescendantSnapshot:
    active_descendants: Mapping[str, int]
    active_direct: frozenset[str]


@dataclass(frozen=True, slots=True)
class TrajectoryStep:
    index: int
    kind: str
    status: str
    client_message_id: str | None
    timing_key: str | None = None
    thinking_ms: int | None = None
    invalid_thinking_duration: bool = False


@dataclass(frozen=True, slots=True)
class Trajectory:
    status: RunStatus
    num_steps: int
    steps: tuple[TrajectoryStep, ...]

    def client_message_ids(self) -> tuple[str, ...]:
        return tuple(step.client_message_id for step in self.steps if step.client_message_id)

    def is_live(self) -> bool:
        return self.status is RunStatus.RUNNING or self.has_live_steps()

    def has_live_steps(self) -> bool:
        return any(live_step_status(step.status) for step in self.steps)

    def has_live_planner_steps(self) -> bool:
        return any(
            step.kind == _PLANNER_STEP_KIND and step.status in _LIVE_STEP_STATUSES
            for step in self.steps
        )

    def has_live_background_steps(self) -> bool:
        return any(
            step.kind != _PLANNER_STEP_KIND and step.status in _LIVE_STEP_STATUSES
            for step in self.steps
        )

    def is_idle_without_planner(self) -> bool:
        return self.status is RunStatus.IDLE and not self.has_live_planner_steps()

    def is_reactive_background_idle(self) -> bool:
        return self.is_idle_without_planner() and self.has_live_background_steps()


def trajectory_summaries(payload: Mapping[str, object]) -> dict[str, object]:
    summaries = payload.get("trajectorySummaries", {})
    if not is_object_dict(summaries):
        raise AgyInterfaceError("GetAllCascadeTrajectories returned invalid trajectorySummaries")
    return summaries


def _parent_id(summary: object) -> str | None:
    if not is_object_dict(summary) or summary.get("killed") is not False:
        return None
    metadata = summary.get("trajectoryMetadata")
    owner = metadata.get("parentConversationId") if is_object_dict(metadata) else None
    return owner if isinstance(owner, str) and owner else None


def is_unkilled_descendant(summaries: Mapping[str, object], parent: str, child: str) -> bool:
    seen = {child}
    if child == parent:
        return False
    while (owner := _parent_id(summaries.get(child))) is not None:
        if owner == parent:
            return True
        if owner in seen:
            break
        seen.add(owner)
        child = owner
    return False


def descendant_ids(
    summaries: Mapping[str, object], parent: str, max_idle_probes: int, *, skip: str | None = None
) -> tuple[str, ...]:
    children: dict[str, list[str]] = defaultdict(list)
    for candidate, summary in summaries.items():
        if candidate and (owner := _parent_id(summary)) is not None:
            children[owner].append(candidate)
    seen = {parent}
    queue = deque([parent])
    running: list[str] = []
    idle: dict[str, datetime] = {}
    while queue:
        for candidate in children[queue.popleft()]:
            if candidate in seen:
                continue
            seen.add(candidate)
            queue.append(candidate)
            if candidate == skip:
                continue
            summary = summaries[candidate]
            if not is_object_dict(summary):
                continue
            if summary.get("status") == "CASCADE_RUN_STATUS_RUNNING":
                running.append(candidate)
            else:
                idle[candidate] = _summary_time(summary)
    return (*running, *nlargest(max_idle_probes, idle, key=idle.__getitem__))


def _is_active_summary(summary: object) -> bool:
    if not is_object_dict(summary):
        return False
    return RunStatus.summary_is_active(summary.get("status"))


def direct_child_descendants(summaries: Mapping[str, object], parent: str) -> DescendantSnapshot:
    children: dict[str, list[str]] = defaultdict(list)
    for candidate, summary in summaries.items():
        if candidate and (owner := _parent_id(summary)) is not None:
            children[owner].append(candidate)
    counts: dict[str, int] = {}
    active_direct: set[str] = set()
    for direct in children[parent]:
        if direct == parent:
            continue
        if _is_active_summary(summaries.get(direct)):
            active_direct.add(direct)
        seen = {parent, direct}
        queue = deque(children[direct])
        active_count = 0
        while queue:
            descendant = queue.popleft()
            if descendant in seen:
                continue
            seen.add(descendant)
            if _is_active_summary(summaries.get(descendant)):
                active_count += 1
            queue.extend(children[descendant])
        counts[direct] = active_count
    return DescendantSnapshot(
        active_descendants=counts,
        active_direct=frozenset(active_direct),
    )


def _summary_time(summary: Mapping[str, object]) -> datetime:
    for field in ("lastModifiedTime", "createdTime"):
        value = summary.get(field)
        if isinstance(value, str):
            try:
                when = datetime.fromisoformat(value)
            except ValueError:
                continue
            if when.tzinfo is not None:
                return when
    return datetime.min.replace(tzinfo=UTC)


def live_step_status(status: object) -> bool:
    return isinstance(status, str) and status in _LIVE_STEP_STATUSES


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


def _listed(value: object) -> list[object]:
    return value if is_object_list(value) else []


def _step(index: int, entry: object) -> TrajectoryStep:
    if not is_object_dict(entry):
        raise AgyInterfaceError(f"trajectory step {index} is not an object")
    kind = entry.get("type")
    status = entry.get("status")
    user_input = entry.get("userInput")
    client_id = user_input.get("clientMessageId") if is_object_dict(user_input) else None
    planner = entry.get("plannerResponse")
    metadata = entry.get("metadata")
    terminal = status == "CORTEX_STEP_STATUS_DONE" and kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
    measured = planner if terminal and is_object_dict(planner) else {}
    meta = metadata if is_object_dict(metadata) else {}
    return TrajectoryStep(
        index=index,
        kind=kind if isinstance(kind, str) else "",
        status=status if isinstance(status, str) else "",
        client_message_id=client_id if isinstance(client_id, str) and client_id else None,
        timing_key=timing_key(index, meta.get("createdAt"), measured.get("thinking")),
        thinking_ms=duration_ms(measured.get("thinkingDuration")),
        invalid_thinking_duration=(
            measured.get("thinkingDuration") is not None
            and duration_ms(measured.get("thinkingDuration")) is None
        ),
    )
