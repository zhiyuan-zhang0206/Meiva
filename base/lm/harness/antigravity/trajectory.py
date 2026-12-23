from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum

from base.api_contracts.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.native_process.background_work import BackgroundItem, BackgroundKind, describe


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

    @staticmethod
    def summary_is_running(summary: object) -> bool:
        return _normalized_summary_status(summary) in _RUNNING_SUMMARY_STATUSES

    @staticmethod
    def summary_is_waiting_for_dependents(summary: object) -> bool:
        return _normalized_summary_status(summary) in _WAITING_SUMMARY_STATUSES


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
_RUNNING_SUMMARY_STATUSES = frozenset(
    {
        "CASCADE_RUN_STATUS_RUNNING",
        "RUNNING",
    }
)
_WAITING_SUMMARY_STATUSES = frozenset(
    {
        "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
        "WAITING_FOR_DEPENDENTS",
    }
)
_ACTIVE_SUMMARY_STATUSES = _RUNNING_SUMMARY_STATUSES | _WAITING_SUMMARY_STATUSES


@dataclass(frozen=True, slots=True)
class DescendantSnapshot:
    active_descendants: Mapping[str, int]
    active_direct: frozenset[str]
    working_direct: frozenset[str] = frozenset()
    schedule_direct: frozenset[str] = frozenset()
    background_direct: frozenset[str] = frozenset()
    # The items of everything below each direct child.
    below: Mapping[str, tuple[BackgroundItem, ...]] = field(
        default_factory=dict[str, tuple[BackgroundItem, ...]]
    )

    @staticmethod
    def parent_of(summary: object) -> str | None:
        if not is_object_dict(summary) or summary.get("killed") is not False:
            return None
        metadata = summary.get("trajectoryMetadata")
        owner = metadata.get("parentConversationId") if is_object_dict(metadata) else None
        return owner if isinstance(owner, str) and owner else None

    @staticmethod
    def waiting_item(cascade_id: str) -> BackgroundItem:
        """A sub-agent that waits on work the CLI does not itemise."""
        return BackgroundItem(
            BackgroundKind.TURN,
            "waiting for dependent work",
            item_id=f"waiting:{cascade_id}",
            parent_id=cascade_id,
        )

    @staticmethod
    def liveness_graph(
        summaries: Mapping[str, object],
        parent: str,
        *,
        extra_working: Collection[str] = (),
        extra_schedules: Collection[str] = (),
        extra_backgrounds: Collection[str] = (),
    ) -> dict[str, DerivedLiveness]:
        """Compute recursive liveness across all non-killed descendants below ``parent``."""
        _, _, derived = _solve_descendant_liveness(
            summaries,
            parent,
            extra_working=extra_working,
            extra_schedules=extra_schedules,
            extra_backgrounds=extra_backgrounds,
        )
        return derived


@dataclass(frozen=True, slots=True)
class TrajectoryStep:
    index: int
    kind: str
    status: str
    client_message_id: str | None
    error: str | None = None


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
        if candidate and (owner := DescendantSnapshot.parent_of(summary)) is not None:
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


def _solve_descendant_liveness(
    summaries: Mapping[str, object],
    parent: str,
    *,
    extra_working: Collection[str] = (),
    extra_schedules: Collection[str] = (),
    extra_backgrounds: Collection[str] = (),
) -> tuple[
    tuple[str, ...],
    dict[str, NodeActivityFacts[str]],
    dict[str, DerivedLiveness],
]:
    children = _children_index(summaries)
    direct = tuple(dict.fromkeys(cid for cid in children.get(parent, ()) if cid != parent))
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
            visible_to_user=False,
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
    return direct, nodes, derived


def direct_child_descendants(
    summaries: Mapping[str, object],
    parent: str,
    *,
    extra_working: Collection[str] = (),
    extra_schedules: Collection[str] = (),
    extra_backgrounds: Collection[str] = (),
) -> DescendantSnapshot:
    direct, nodes, derived = _solve_descendant_liveness(
        summaries,
        parent,
        extra_working=extra_working,
        extra_schedules=extra_schedules,
        extra_backgrounds=extra_backgrounds,
    )
    counts = {cid: derived[cid].active_descendants_count for cid in direct}
    working_direct = frozenset(cid for cid in direct if derived[cid].working)
    schedule_direct = frozenset(cid for cid in direct if nodes[cid].schedules)
    background_direct = frozenset(
        cid for cid in direct if nodes[cid].shells or nodes[cid].background
    )
    active_direct = working_direct | schedule_direct | background_direct
    return DescendantSnapshot(
        active_descendants=counts,
        active_direct=active_direct,
        working_direct=working_direct,
        schedule_direct=schedule_direct,
        background_direct=background_direct,
        below={cid: _items_below(summaries, cid, nodes, derived) for cid in direct},
    )


def _items_below(
    summaries: Mapping[str, object],
    root: str,
    nodes: Mapping[str, NodeActivityFacts[str]],
    derived: Mapping[str, DerivedLiveness],
) -> tuple[BackgroundItem, ...]:
    """The active sub-agents below `root`, parents first, with what each is waiting on."""
    items: list[BackgroundItem] = []
    for cid in descendant_cascade_ids(summaries, root):
        if not derived[cid].active:
            continue
        summary = summaries.get(cid)
        label = summary.get("summary") if is_object_dict(summary) else None
        working = derived[cid].working
        items.append(
            BackgroundItem(
                BackgroundKind.AGENT,
                describe(label if isinstance(label, str) and label else f"sub-agent ({cid})"),
                item_id=cid,
                working=working,
                parent_id=DescendantSnapshot.parent_of(summary),
            )
        )
        node = nodes[cid]
        if not working and (node.shells or node.schedules or node.background):
            items.append(DescendantSnapshot.waiting_item(cid))
    return tuple(items)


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
    return TrajectoryStep(
        index=index,
        kind=kind if isinstance(kind, str) else "",
        status=status if isinstance(status, str) else "",
        client_message_id=client_id if isinstance(client_id, str) and client_id else None,
        error=_step_error(entry),
    )
