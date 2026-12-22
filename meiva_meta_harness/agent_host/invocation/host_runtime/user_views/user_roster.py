import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from base.api_contracts.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
)
from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus

_log = logging.getLogger(__name__)
_JSON = "application/json"

type _GraphKey = (
    UUID
    | tuple[Literal["harness"], UUID, str]
    | tuple[Literal["nested"], UUID, int]
    | tuple[Literal["nested-h"], UUID, str, int]
)


@dataclass(frozen=True, slots=True)
class AgentRoute:
    """Where one Agent is hosted: the node that answers for it."""

    agent: UUID
    audience: str


type ReadRosterActivity = Callable[[AgentRoute], Awaitable[LiveUserAgent | None]]


class ReadWorkerObservations(Protocol):
    async def __call__(
        self, *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]: ...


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


def _is_active_subagent(worker: LiveSubagent) -> bool:
    if worker.display_to_user:
        return False
    if worker.active is not None:
        return worker.active
    return (
        worker.status == "running"
        or bool(worker.working)
        or bool(worker.has_live_schedule)
        or bool(worker.has_live_background)
        or max(
            worker.active_shells_count,
            worker.active_schedules_count,
            worker.active_descendants_count or 0,
            worker.active_workers_count,
        )
        > 0
    )


def _worker_order(worker: LiveSubagent) -> tuple[bool, float, str]:
    recent = worker.last_active_at or worker.started_at
    identity = str(worker.agent) if worker.agent is not None else (worker.external_id or "")
    is_working = worker.working if worker.working is not None else worker.status == "running"
    return (
        is_working,
        float("-inf") if recent is None else recent.timestamp(),
        identity,
    )


def _hidden_workers(
    children: Mapping[UUID, Mapping[UUID, LiveSubagent]],
    entries: Mapping[UUID, LiveUserAgent],
) -> tuple[dict[UUID, LiveSubagent], defaultdict[UUID, set[UUID]]]:
    hidden: dict[UUID, LiveSubagent] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if worker.agent is not None and not worker.display_to_user:
                parents[worker.agent].add(parent)
                if worker.agent not in entries:
                    hidden[worker.agent] = worker
    return hidden, parents


def _nested_count(worker: LiveSubagent) -> int:
    return (
        worker.active_descendants_count
        if worker.active_descendants_count is not None
        else worker.active_workers_count
    )


def _add_nested_leaves(
    nodes: list[NodeActivityFacts[_GraphKey]],
    *,
    owner: UUID,
    harness_id: str | None,
    count: int,
) -> tuple[_GraphKey, ...]:
    keys: list[_GraphKey] = []
    for index in range(count):
        key: _GraphKey = (
            ("nested", owner, index)
            if harness_id is None
            else ("nested-h", owner, harness_id, index)
        )
        keys.append(key)
        nodes.append(NodeActivityFacts(agent_id=key, has_live_background=True))
    return tuple(keys)


def _live_children_map(
    live_ids: set[UUID],
    hidden: Mapping[UUID, LiveSubagent],
    parents: Mapping[UUID, UUID],
    hidden_parents: Mapping[UUID, set[UUID]],
) -> defaultdict[UUID, list[UUID]]:
    live_children: defaultdict[UUID, list[UUID]] = defaultdict(list)
    for node_id in live_ids:
        nearest = lineage_end(node_id, parents, live_ids)
        if nearest is not None and nearest in live_ids and nearest != node_id:
            live_children[nearest].append(node_id)
        elif node_id in hidden:
            for parent_id in hidden_parents.get(node_id, ()):
                if parent_id in live_ids and parent_id != node_id:
                    live_children[parent_id].append(node_id)
    return live_children


def _harness_child_nodes(
    agent: UUID,
    subagents: Sequence[LiveSubagent] | None,
    nodes: list[NodeActivityFacts[_GraphKey]],
) -> tuple[_GraphKey, ...]:
    harness_keys: list[_GraphKey] = []
    for child in subagents or ():
        if child.source != "harness" or child.external_id is None or not _is_active_subagent(child):
            continue
        h_key: _GraphKey = ("harness", agent, child.external_id)
        nested = _nested_count(child)
        synth = _add_nested_leaves(nodes, owner=agent, harness_id=child.external_id, count=nested)
        h_working = child.working if child.working is not None else child.status == "running"
        h_sched = bool(child.has_live_schedule)
        h_bg = bool(child.has_live_background) or (not h_working and not h_sched and not synth)
        nodes.append(
            NodeActivityFacts(
                agent_id=h_key,
                working=h_working,
                has_live_schedule=h_sched,
                has_live_background=h_bg,
                harness_descendants=synth,
            )
        )
        harness_keys.append(h_key)
    return tuple(harness_keys)


def _entry_liveness_node(
    agent: UUID,
    row: LiveUserAgent,
    children: tuple[UUID, ...],
    nodes: list[NodeActivityFacts[_GraphKey]],
) -> NodeActivityFacts[_GraphKey]:
    harness_keys = _harness_child_nodes(agent, row.subagents, nodes)
    working = row.working if row.working is not None else row.status == "running"
    has_sched = (
        row.has_live_schedule if row.has_live_schedule is not None else bool(row.active_schedules)
    )
    has_bg = (
        row.has_live_background
        if row.has_live_background is not None
        else row.active_shells_count > 0
    )
    return NodeActivityFacts(
        agent_id=agent,
        reachable=row.liveness != "unavailable",
        working=working,
        has_live_schedule=has_sched,
        has_live_background=has_bg,
        visible_to_user=row.worker is None or row.worker.display_to_user,
        children=children,
        harness_descendants=harness_keys,
    )


def _hidden_liveness_node(
    agent: UUID,
    worker: LiveSubagent,
    children: tuple[UUID, ...],
    nodes: list[NodeActivityFacts[_GraphKey]],
) -> NodeActivityFacts[_GraphKey]:
    synth = _add_nested_leaves(nodes, owner=agent, harness_id=None, count=_nested_count(worker))
    working = worker.working if worker.working is not None else worker.status == "running"
    has_sched = (
        worker.has_live_schedule
        if worker.has_live_schedule is not None
        else worker.active_schedules_count > 0
    )
    has_bg = (
        worker.has_live_background
        if worker.has_live_background is not None
        else worker.active_shells_count > 0
    )
    return NodeActivityFacts(
        agent_id=agent,
        reachable=worker.liveness != "unavailable",
        working=working,
        has_live_schedule=has_sched,
        has_live_background=has_bg,
        visible_to_user=False,
        children=children,
        harness_descendants=synth,
    )


def _build_liveness_nodes(
    entries: Mapping[UUID, LiveUserAgent],
    hidden: Mapping[UUID, LiveSubagent],
    parents: Mapping[UUID, UUID],
    hidden_parents: Mapping[UUID, set[UUID]],
) -> list[NodeActivityFacts[_GraphKey]]:
    live_children = _live_children_map(set(entries) | set(hidden), hidden, parents, hidden_parents)
    nodes: list[NodeActivityFacts[_GraphKey]] = []
    for agent, row in entries.items():
        nodes.append(_entry_liveness_node(agent, row, tuple(live_children.get(agent, ())), nodes))
    for agent, worker in hidden.items():
        nodes.append(
            _hidden_liveness_node(agent, worker, tuple(live_children.get(agent, ())), nodes)
        )
    return nodes


@dataclass(frozen=True, slots=True)
class ClusterLiveness:
    """What is known about one Agent, and the Hosts that did not answer while asking."""

    derived: DerivedLiveness
    unavailable_hosts: tuple[str, ...] = ()


def solve_agent(
    agent: UUID,
    row: LiveUserAgent | None,
    descendants: Sequence[WorkerObservation],
    parents: Mapping[UUID, UUID],
) -> DerivedLiveness:
    """Whether one Agent is busy: the roster's graph, built over it and all its descendants.

    `row` is None when the Agent is not running on its Host, so only descendants can be busy.
    """
    workers = {
        item.worker.agent: item.worker
        for item in descendants
        if item.worker.agent is not None and item.worker.agent != agent
    }
    entries = {} if row is None else {agent: row}
    nodes = _build_liveness_nodes(entries, workers, parents, {})
    if row is None:
        members = {agent, *workers}
        children = tuple(one for one in workers if lineage_end(one, parents, members) == agent)
        nodes.append(NodeActivityFacts(agent_id=agent, children=children))
    return derive_liveness_graph(nodes)[agent]


def _apply_worker_liveness(worker: LiveSubagent, derived: DerivedLiveness) -> LiveSubagent:
    return worker.model_copy(
        update={
            "status": "running" if derived.working else "idling",
            "working": derived.working,
            "active": derived.active,
            "liveness": derived.state,
            "active_descendants_count": derived.active_descendants_count,
            "active_hidden_descendants_count": derived.active_hidden_descendants_count,
            "active_workers_count": derived.active_hidden_descendants_count,
        }
    )


def _active_children(
    hidden: Mapping[UUID, LiveSubagent],
    hidden_parents: Mapping[UUID, set[UUID]],
    solved: Mapping[_GraphKey, DerivedLiveness],
) -> dict[UUID, tuple[LiveSubagent, ...]]:
    grouped: defaultdict[UUID, list[LiveSubagent]] = defaultdict(list)
    for agent, worker in hidden.items():
        derived = solved[agent]
        if not derived.active:
            continue
        updated = _apply_worker_liveness(worker, derived)
        for parent in hidden_parents.get(agent, ()):
            grouped[parent].append(updated)
    return {
        parent: tuple(sorted(workers, key=_worker_order, reverse=True))
        for parent, workers in grouped.items()
    }


def _visible_entry(
    agent: UUID,
    row: LiveUserAgent,
    active: Mapping[UUID, tuple[LiveSubagent, ...]],
    solved: Mapping[_GraphKey, DerivedLiveness],
) -> dict[str, object]:
    value = row.model_dump(
        mode="json",
        exclude={
            "worker",
            "subagents",
            "worker_observations",
            "has_live_schedule",
            "has_live_background",
        },
    )
    platform_workers = active.get(agent, ())
    harness_workers = tuple(
        _apply_worker_liveness(child, solved[("harness", agent, child.external_id)])
        for child in row.subagents or ()
        if child.source == "harness"
        and child.external_id is not None
        and _is_active_subagent(child)
        and ("harness", agent, child.external_id) in solved
    )
    workers = tuple(sorted((*platform_workers, *harness_workers), key=_worker_order, reverse=True))
    if workers:
        value["subagents"] = [child.model_dump(mode="json") for child in workers]
    derived = solved[agent]
    value["status"] = "running" if derived.working else "idling"
    value["working"] = derived.working
    value["active"] = derived.active
    value["liveness"] = derived.state
    value["active_descendants_count"] = derived.active_descendants_count
    value["active_hidden_descendants_count"] = derived.active_hidden_descendants_count
    value["active_workers_count"] = derived.active_hidden_descendants_count
    return value


def roster_parent_links(
    entries: Mapping[UUID, LiveUserAgent],
    observations: Sequence[WorkerObservation],
) -> dict[UUID, UUID]:
    parents = {
        item.worker.agent: item.parent
        for item in (
            *observations,
            *(obs for row in entries.values() for obs in _host_observations(row)),
        )
        if item.worker.agent is not None
    }
    parents.update(
        (agent, row.parent.agent) for agent, row in entries.items() if row.parent is not None
    )
    return parents


def _merged_parent_links(
    entries: Mapping[UUID, LiveUserAgent],
    local_children: Sequence[WorkerObservation],
    children: Mapping[UUID, Mapping[UUID, LiveSubagent]],
    parent_links: Mapping[UUID, UUID] | None,
) -> dict[UUID, UUID]:
    parents = dict(parent_links) if parent_links is not None else {}
    for child_id, parent_id in roster_parent_links(entries, local_children).items():
        _ = parents.setdefault(child_id, parent_id)
    for parent_id, workers in children.items():
        for child_id in workers:
            _ = parents.setdefault(child_id, parent_id)
    return parents


def visible_roster(
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
    *,
    focus: RosterFocus | None = None,
    parent_links: Mapping[UUID, UUID] | None = None,
) -> list[dict[str, object]]:
    children = _worker_children(entries, local_children)
    hidden, hidden_parents = _hidden_workers(children, entries)
    parents = _merged_parent_links(entries, local_children, children, parent_links)
    solved = derive_liveness_graph(_build_liveness_nodes(entries, hidden, parents, hidden_parents))
    active = _active_children(hidden, hidden_parents, solved)
    listed = {
        agent: row
        for agent, row in entries.items()
        if row.worker is None
        or row.worker.display_to_user
        or (focus is not None and focus.matches(agent, row.alias))
    }
    visible_ids = set(listed)
    visible: list[dict[str, object]] = []
    for agent, row in listed.items():
        value = _visible_entry(agent, row, active, solved)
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
