import logging
from collections import defaultdict
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.chat.live_chat import (
    LiveAgentParent,
    LiveDescendant,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.runtime.agent.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
)
from mmhr.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus

_log = logging.getLogger(__name__)
_JSON = "application/json"

# An Agent, or a harness's descendant named by the Agent that runs it and its external id.
type _GraphKey = UUID | tuple[UUID, str]
type _Harness = Mapping[UUID, Mapping[str, LiveDescendant]]


@dataclass(frozen=True, slots=True)
class AgentRoute:
    """Where one Agent is hosted: the node that answers for it."""

    agent: UUID
    audience: str


class ReadWorkerObservations(Protocol):
    async def __call__(
        self, *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]: ...


def _host_observations(row: LiveUserAgent) -> tuple[WorkerObservation, ...]:
    if row.worker_observations is not None:
        return tuple(item for item in row.worker_observations if item.worker.node == row.node)
    return tuple(
        WorkerObservation(parent=row.agent, worker=child)
        for child in row.descendants or ()
        if child.source == "platform" and child.agent is not None and child.node == row.node
    )


def _worker_children(
    entries: Mapping[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
    listed: Mapping[UUID, LiveUserAgent],
) -> dict[UUID, dict[UUID, LiveDescendant]]:
    children: dict[UUID, dict[UUID, LiveDescendant]] = {}
    observations = (
        *local_children,
        *(item for row in entries.values() for item in _host_observations(row)),
    )
    for item in observations:
        child = item.worker
        if child.agent is not None and child.agent != item.parent and child.agent not in listed:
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


def _harness_children(
    entries: Mapping[UUID, LiveUserAgent], observations: Sequence[WorkerObservation]
) -> dict[UUID, dict[str, LiveDescendant]]:
    """Each Agent's harness descendants, from its own row or from another Host's observations."""
    harness: defaultdict[UUID, dict[str, LiveDescendant]] = defaultdict(dict)
    listed = (
        *observations,
        *(item for row in entries.values() for item in row.worker_observations or ()),
        *(
            WorkerObservation(parent=agent, worker=child)
            for agent, row in entries.items()
            for child in row.descendants or ()
        ),
    )
    for item in listed:
        if item.worker.external_id is not None:
            harness[item.parent][item.worker.external_id] = item.worker
    return dict(harness)


def _worker_order(worker: LiveDescendant) -> tuple[bool, float, str]:
    recent = worker.last_active_at or worker.started_at
    identity = str(worker.agent) if worker.agent is not None else (worker.external_id or "")
    is_working = worker.working if worker.working is not None else worker.status == "running"
    return (
        is_working,
        float("-inf") if recent is None else recent.timestamp(),
        identity,
    )


def _hidden_workers(
    children: Mapping[UUID, Mapping[UUID, LiveDescendant]],
    entries: Mapping[UUID, LiveUserAgent],
    listed: Mapping[UUID, LiveUserAgent],
) -> tuple[dict[UUID, LiveDescendant], defaultdict[UUID, set[UUID]]]:
    hidden: dict[UUID, LiveDescendant] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if worker.agent is not None and not worker.display_to_user:
                parents[worker.agent].add(parent)
                if worker.agent not in listed:
                    hidden[worker.agent] = worker
    for agent, row in entries.items():
        if agent not in listed and row.worker is not None:
            _ = hidden.setdefault(agent, row.worker)
    return hidden, parents


def _live_children_map(
    live_ids: set[UUID],
    hidden: Mapping[UUID, LiveDescendant],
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


def _node_facts(
    key: _GraphKey,
    node: LiveDescendant | LiveUserAgent,
    children: tuple[_GraphKey, ...],
) -> NodeActivityFacts[_GraphKey]:
    """What one record says about its own node, whatever kind of node it is."""
    return NodeActivityFacts(
        agent_id=key,
        reachable=node.liveness != "unavailable",
        working=node.working if node.working is not None else node.status == "running",
        shells=node.active_shells_count,
        # A row's count is filled in by `_visible_entry`; until then its schedules are the list.
        schedules=node.active_schedules_count
        if isinstance(node, LiveDescendant)
        else len(node.active_schedules or ()),
        background=bool(node.has_live_background),
        children=children,
    )


def _harness_edges(
    owner: UUID, harness: Mapping[str, LiveDescendant]
) -> defaultdict[str | None, list[tuple[UUID, str]]]:
    """The keys below each of `owner`'s harness descendants; under None, those below `owner`."""
    edges: defaultdict[str | None, list[tuple[UUID, str]]] = defaultdict(list)
    for external_id, child in harness.items():
        above = child.parent_id if child.parent_id in harness else None
        edges[above].append((owner, external_id))
    return edges


def _build_liveness_nodes(
    entries: Mapping[UUID, LiveUserAgent],
    hidden: Mapping[UUID, LiveDescendant],
    harness: _Harness,
    parents: Mapping[UUID, UUID],
    hidden_parents: Mapping[UUID, set[UUID]],
) -> list[NodeActivityFacts[_GraphKey]]:
    edges_map = _live_children_map(set(entries) | set(hidden), hidden, parents, hidden_parents)
    nodes: list[NodeActivityFacts[_GraphKey]] = []
    # Prefer the authoritative LiveUserAgent record when a hidden agent is also in entries.
    rows: dict[UUID, LiveDescendant | LiveUserAgent] = {**hidden, **entries}
    for agent, record in rows.items():
        edges = _harness_edges(agent, harness.get(agent, {}))
        below: tuple[_GraphKey, ...] = (*edges_map.get(agent, ()), *edges[None])
        nodes.append(_node_facts(agent, record, below))
        nodes.extend(
            _node_facts((agent, external_id), child, tuple(edges[external_id]))
            for external_id, child in harness.get(agent, {}).items()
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
    harness = _harness_children(entries, descendants)
    nodes = _build_liveness_nodes(entries, workers, harness, parents, {})
    if row is None:
        members = {agent, *workers}
        below: tuple[_GraphKey, ...] = tuple(
            one for one in workers if lineage_end(one, parents, members) == agent
        )
        nodes.append(NodeActivityFacts(agent_id=agent, children=below))
    return derive_liveness_graph(nodes)[agent]


def _apply_liveness(node: LiveDescendant, derived: DerivedLiveness) -> LiveDescendant:
    return node.model_copy(
        update={
            "status": "running" if derived.working else "idling",
            "working": derived.working,
            "active": derived.active,
            "liveness": derived.state,
            "active_descendants_count": derived.active_descendants_count,
        }
    )


def _as_descendant(row: LiveUserAgent) -> LiveDescendant:
    """Keep a hidden conversation's own work when it appears under another row."""
    worker = row.worker
    return LiveDescendant(
        agent=row.agent,
        alias=row.alias,
        label=row.label if worker is None else row.label or worker.label,
        status=row.status or "idling",
        harness=row.harness,
        node=row.node,
        model=row.llm_model if worker is None else row.llm_model or worker.model,
        started_at=row.spawned_at,
        last_active_at=None if worker is None else worker.last_active_at,
        shells=row.shells,
        active_shells_count=row.active_shells_count,
        active_schedules=row.active_schedules,
        active_schedules_count=len(row.active_schedules or ()),
        has_live_background=row.has_live_background,
    )


@dataclass(frozen=True, slots=True)
class _Forest:
    """The active descendants a row lists, up to the next sidebar row."""

    descendants: Mapping[_GraphKey, LiveDescendant]
    children: Mapping[_GraphKey, tuple[_GraphKey, ...]]
    solved: Mapping[_GraphKey, DerivedLiveness]

    def below(self, agent: UUID) -> tuple[LiveDescendant, ...]:
        """List level by level so a descendant's parent comes first."""
        listed: list[LiveDescendant] = []
        seen: set[_GraphKey] = {agent}
        level: list[_GraphKey] = [agent]
        while level:
            found: list[tuple[_GraphKey, LiveDescendant]] = []
            for owner in level:
                above = (
                    owner[1] if isinstance(owner, tuple) else None if owner == agent else str(owner)
                )
                for key in self.children[owner]:
                    if key in seen:
                        continue
                    seen.add(key)
                    node = _apply_liveness(self.descendants[key], self.solved[key])
                    found.append((key, node.model_copy(update={"parent_id": above})))
            found.sort(key=lambda one: _worker_order(one[1]), reverse=True)
            listed.extend(node for _, node in found)
            level = [key for key, _ in found]
        return tuple(listed)


def _unshown_forest(
    nodes: Sequence[NodeActivityFacts[_GraphKey]],
    entries: Mapping[UUID, LiveUserAgent],
    hidden: Mapping[UUID, LiveDescendant],
    harness: _Harness,
    shown: set[UUID],
) -> _Forest:
    work = [
        replace(node, children=tuple(child for child in node.children if child not in shown))
        for node in nodes
    ]
    # Prune sidebar links before propagating activity. An idle relay above a sidebar row
    # remains active in the domain, while only unshown work can earn it a row here.
    unshown = derive_liveness_graph(work)
    children = {
        node.agent_id: tuple(child for child in node.children if unshown[child].active)
        for node in work
    }
    descendants: dict[_GraphKey, LiveDescendant] = dict(hidden.items())
    descendants.update(
        (agent, _as_descendant(row)) for agent, row in entries.items() if agent not in shown
    )
    descendants.update(
        ((owner, external_id), row)
        for owner, workers in harness.items()
        for external_id, row in workers.items()
        if (owner, external_id) in unshown
    )
    return _Forest(descendants, children, derive_liveness_graph(nodes))


def _visible_entry(
    row: LiveUserAgent,
    forest: _Forest,
    parents: Mapping[UUID, UUID],
    listed: Mapping[UUID, LiveUserAgent],
) -> dict[str, object]:
    agent = row.agent
    value = row.model_dump(
        mode="json",
        exclude={"worker", "descendants", "worker_observations", "has_live_background", "parent"},
    )
    descendants = forest.below(agent)
    if descendants:
        value["descendants"] = [child.model_dump(mode="json") for child in descendants]
    derived = forest.solved[agent]
    value["status"] = "running" if derived.working else "idling"
    value["working"] = derived.working
    value["active"] = derived.active
    value["liveness"] = derived.state
    value["active_schedules_count"] = len(row.active_schedules or ())
    value["active_descendants_count"] = derived.active_descendants_count
    nearest = lineage_end(agent, parents, listed)
    if nearest is not None and nearest in listed:
        parent = row.parent
        if parent is None or parent.agent != nearest:
            parent = LiveAgentParent(agent=nearest, alias=listed[nearest].alias)
        value["parent"] = parent.model_dump(mode="json")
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
    children: Mapping[UUID, Mapping[UUID, LiveDescendant]],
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
    roster = {
        agent: row
        for agent, row in entries.items()
        if row.worker is None or row.worker.display_to_user
    }
    shown = {
        agent for agent, row in roster.items() if row.chat_view is None or not row.chat_view.hidden
    }
    children = _worker_children(entries, local_children, roster)
    hidden, hidden_parents = _hidden_workers(children, entries, roster)
    parents = _merged_parent_links(entries, local_children, children, parent_links)
    harness = _harness_children(entries, local_children)
    nodes = _build_liveness_nodes(entries, hidden, harness, parents, hidden_parents)
    forest = _unshown_forest(nodes, entries, hidden, harness, shown)
    listed = {
        agent: row
        for agent, row in entries.items()
        if agent in roster or (focus is not None and focus.matches(agent, row.alias))
    }
    return [_visible_entry(row, forest, parents, listed) for row in listed.values()]


def lineage_end(agent: UUID, parents: Mapping[UUID, UUID], stop: Container[UUID]) -> UUID | None:
    """First ancestor in stop, or the first UUID whose own parent is unknown."""
    seen = {agent}
    current = parents.get(agent)
    while current is not None and current not in seen:
        if current in stop or current not in parents:
            return current
        seen.add(current)
        current = parents[current]
    return None
