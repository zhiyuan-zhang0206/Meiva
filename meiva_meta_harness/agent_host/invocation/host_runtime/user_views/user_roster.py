import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus

_log = logging.getLogger(__name__)
_JSON = "application/json"


@dataclass(frozen=True, slots=True)
class AgentRoute:
    """Where one Agent is hosted: the node that answers for it."""

    agent: UUID
    audience: str


type ReadRosterActivity = Callable[[AgentRoute], Awaitable[LiveUserAgent | None]]


class ReadWorkerObservations(Protocol):
    async def __call__(self, *roots: UUID) -> tuple[WorkerObservation, ...]: ...


def _host_observations(row: LiveUserAgent) -> tuple[WorkerObservation, ...]:
    if row.worker_observations is not None:
        return tuple(item for item in row.worker_observations if item.worker.node == row.node)
    return tuple(
        WorkerObservation(parent=row.agent, worker=child)
        for child in row.subagents or ()
        if child.source == "platform" and child.agent is not None and child.node == row.node
    )


def _worker_children(
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
) -> dict[UUID, dict[UUID, LiveSubagent]]:
    children: dict[UUID, dict[UUID, LiveSubagent]] = {}
    observations = (
        *local_children,
        *(item for row in entries.values() for item in _host_observations(row)),
    )
    for item in observations:
        child = item.worker
        if child.agent is not None and child.agent != item.parent and child.agent not in entries:
            children.setdefault(item.parent, {})[child.agent] = child
    for agent, row in entries.items():
        if (
            row.parent is not None
            and row.parent.agent != agent
            and row.worker is not None
            and row.worker.agent == agent
            and row.worker.node == row.node
        ):
            children.setdefault(row.parent.agent, {})[agent] = row.worker
    return children


def _is_active_worker(worker: LiveSubagent) -> bool:
    return not worker.display_to_user and (
        worker.status == "running"
        or max(
            worker.active_shells_count,
            worker.active_schedules_count,
            worker.active_workers_count,
        )
        > 0
    )


def _active_worker_ids(
    hidden: dict[UUID, LiveSubagent], parents: defaultdict[UUID, set[UUID]]
) -> set[UUID]:
    active = {agent for agent, worker in hidden.items() if _is_active_worker(worker)}
    pending = list(active)
    while pending:
        for parent in parents[pending.pop()]:
            if parent in hidden and parent not in active:
                active.add(parent)
                pending.append(parent)
    return active


def _worker_order(worker: LiveSubagent) -> tuple[bool, float, str]:
    recent = worker.last_active_at or worker.started_at
    identity = str(worker.agent) if worker.agent is not None else (worker.external_id or "")
    return (
        worker.status == "running",
        float("-inf") if recent is None else recent.timestamp(),
        identity,
    )


def _active_children(
    children: dict[UUID, dict[UUID, LiveSubagent]],
) -> dict[UUID, tuple[LiveSubagent, ...]]:
    hidden: dict[UUID, LiveSubagent] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if worker.agent is not None and not worker.display_to_user:
                hidden[worker.agent] = worker
                parents[worker.agent].add(parent)
    active = _active_worker_ids(hidden, parents)
    grouped: defaultdict[UUID, list[LiveSubagent]] = defaultdict(list)
    for agent in active:
        worker = hidden[agent]
        count = worker.active_workers_count + sum(
            child in active for child in children.get(agent, {})
        )
        worker = worker.model_copy(update={"active_workers_count": count})
        for parent in parents[agent]:
            grouped[parent].append(worker)
    return {
        parent: tuple(sorted(workers, key=_worker_order, reverse=True))
        for parent, workers in grouped.items()
    }


def _visible_entry(
    agent: UUID,
    row: LiveUserAgent,
    children: Mapping[UUID, Mapping[UUID, LiveSubagent]],
    active: Mapping[UUID, tuple[LiveSubagent, ...]],
) -> dict[str, object]:
    value = row.model_dump(mode="json", exclude={"worker", "subagents", "worker_observations"})
    platform_workers = active.get(agent, ())
    harness_workers = tuple(
        child
        for child in row.subagents or ()
        if child.source == "harness" and _is_active_worker(child)
    )
    workers = tuple(sorted((*platform_workers, *harness_workers), key=_worker_order, reverse=True))
    if workers:
        value["subagents"] = [child.model_dump(mode="json") for child in workers]
    if agent in children or harness_workers or value.get("active_workers_count") is not None:
        value["active_workers_count"] = len(workers)
    return value


def roster_parent_links(
    entries: Mapping[UUID, LiveUserAgent],
    observations: Sequence[WorkerObservation],
) -> dict[UUID, UUID]:
    parents = {
        item.worker.agent: item.parent for item in observations if item.worker.agent is not None
    }
    parents.update(
        (agent, row.parent.agent) for agent, row in entries.items() if row.parent is not None
    )
    return parents


def visible_roster(
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
    *,
    focus: RosterFocus | None = None,
    parent_links: Mapping[UUID, UUID] | None = None,
) -> list[dict[str, object]]:
    children = _worker_children(entries, local_children)
    active = _active_children(children)
    listed = {
        agent: row
        for agent, row in entries.items()
        if row.worker is None
        or row.worker.display_to_user
        or (focus is not None and focus.matches(agent, row.alias))
    }
    visible_ids = set(listed)
    parents = roster_parent_links(entries, local_children) if parent_links is None else parent_links
    visible: list[dict[str, object]] = []
    for agent, row in listed.items():
        value = _visible_entry(agent, row, children, active)
        nearest = lineage_end(agent, parents, visible_ids)
        if nearest is None or nearest not in visible_ids:
            _ = value.pop("parent", None)
        elif row.parent is None or row.parent.agent != nearest:
            parent_row = listed.get(nearest)
            alias = None if parent_row is None else parent_row.alias
            value["parent"] = LiveAgentParent(agent=nearest, alias=alias).model_dump(mode="json")
        visible.append(value)
    return visible


def lineage_end(agent: UUID, parents: Mapping[UUID, UUID], stop: set[UUID]) -> UUID | None:
    """First ancestor in stop, or the first UUID whose own parent is unknown."""
    seen = {agent}
    current = parents.get(agent)
    while current is not None and current not in seen:
        if current in stop or current not in parents:
            return current
        seen.add(current)
        current = parents[current]
    return None
