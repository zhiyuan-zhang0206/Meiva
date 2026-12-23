import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from base.api_contracts.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
)
from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveDescendant,
    LiveUserAgent,
    WorkerObservation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus

_log = logging.getLogger(__name__)
_JSON = "application/json"

# An Agent, or a harness's descendant named by the Agent that runs it and its external id.
type _GraphKey = UUID | tuple[UUID, str]
type _Harness = Mapping[UUID, Mapping[str, LiveDescendant]]

# How many descendants a roster row lists. The counts cover all of them.
MAX_LISTED_DESCENDANTS = 64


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
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
) -> dict[UUID, dict[UUID, LiveDescendant]]:
    children: dict[UUID, dict[UUID, LiveDescendant]] = {}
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
) -> tuple[dict[UUID, LiveDescendant], defaultdict[UUID, set[UUID]]]:
    hidden: dict[UUID, LiveDescendant] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if worker.agent is not None and not worker.display_to_user:
                parents[worker.agent].add(parent)
                if worker.agent not in entries:
                    hidden[worker.agent] = worker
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
    *,
    visible: bool,
    children: tuple[_GraphKey, ...],
) -> NodeActivityFacts[_GraphKey]:
    """What one record says about its own node, whatever kind of node it is."""
    return NodeActivityFacts(
        agent_id=key,
        reachable=node.liveness != "unavailable",
        working=node.working if node.working is not None else node.status == "running",
        shells=node.active_shells_count,
        # A row's count is filled in here; its own schedules are the list.
        schedules=node.active_schedules_count
        if isinstance(node, LiveDescendant)
        else len(node.active_schedules or ()),
        background=bool(node.has_live_background),
        visible_to_user=visible,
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
    live_children = _live_children_map(set(entries) | set(hidden), hidden, parents, hidden_parents)
    nodes: list[NodeActivityFacts[_GraphKey]] = []
    rows: dict[UUID, tuple[LiveDescendant | LiveUserAgent, bool]] = {
        agent: (row, row.worker is None or row.worker.display_to_user)
        for agent, row in entries.items()
    }
    rows.update((agent, (worker, False)) for agent, worker in hidden.items())
    for agent, (record, visible) in rows.items():
        edges = _harness_edges(agent, harness.get(agent, {}))
        below: tuple[_GraphKey, ...] = (*live_children.get(agent, ()), *edges[None])
        nodes.append(_node_facts(agent, record, visible=visible, children=below))
        nodes.extend(
            _node_facts(
                (agent, external_id), child, visible=False, children=tuple(edges[external_id])
            )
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
            "active_shells_count": derived.shells_count,
            "active_schedules_count": derived.schedules_count,
            "active_descendants_count": derived.active_descendants_count,
            "active_hidden_descendants_count": derived.active_hidden_descendants_count,
        }
    )


@dataclass(frozen=True, slots=True)
class _Forest:
    """The descendants a row lists: everything below it up to the next Agent with its own row."""

    hidden: Mapping[UUID, LiveDescendant]
    hidden_children: Mapping[UUID, set[UUID]]
    harness: _Harness
    solved: Mapping[_GraphKey, DerivedLiveness]

    def below(self, agent: UUID) -> tuple[LiveDescendant, ...]:
        """The active ones, level by level, so a listed one's parent is listed too."""
        listed: list[LiveDescendant] = []
        seen: set[UUID] = {agent}
        # Each is an Agent or a harness descendant, with the Agent that runs or parents it.
        level: list[tuple[UUID, str | None]] = [(agent, None)]
        while level and len(listed) < MAX_LISTED_DESCENDANTS:
            found: list[tuple[LiveDescendant, tuple[UUID, str | None]]] = []
            for owner, external_id in level:
                above = external_id or (None if owner == agent else str(owner))
                edges = _harness_edges(owner, self.harness.get(owner, {}))
                for key in edges[external_id]:
                    node = _apply_liveness(self.harness[owner][key[1]], self.solved[key])
                    found.append((node.model_copy(update={"parent_id": above}), key))
                if external_id is not None:
                    continue
                for child in (self.hidden_children.get(owner, set()) & self.hidden.keys()) - seen:
                    seen.add(child)
                    node = _apply_liveness(self.hidden[child], self.solved[child])
                    found.append((node.model_copy(update={"parent_id": above}), (child, None)))
            active = [one for one in found if one[0].active]
            active.sort(key=lambda one: _worker_order(one[0]), reverse=True)
            listed.extend(node for node, _ in active)
            level = [key for _, key in active]
        return tuple(listed[:MAX_LISTED_DESCENDANTS])


def _visible_entry(agent: UUID, row: LiveUserAgent, forest: _Forest) -> dict[str, object]:
    value = row.model_dump(
        mode="json",
        exclude={"worker", "descendants", "worker_observations", "has_live_background"},
    )
    listed = forest.below(agent)
    if listed:
        value["descendants"] = [child.model_dump(mode="json") for child in listed]
    derived = forest.solved[agent]
    value["status"] = "running" if derived.working else "idling"
    value["working"] = derived.working
    value["active"] = derived.active
    value["liveness"] = derived.state
    value["active_shells_count"] = derived.shells_count
    value["active_schedules_count"] = derived.schedules_count
    value["active_descendants_count"] = derived.active_descendants_count
    value["active_hidden_descendants_count"] = derived.active_hidden_descendants_count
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
    children = _worker_children(entries, local_children)
    hidden, hidden_parents = _hidden_workers(children, entries)
    parents = _merged_parent_links(entries, local_children, children, parent_links)
    harness = _harness_children(entries, local_children)
    solved = derive_liveness_graph(
        _build_liveness_nodes(entries, hidden, harness, parents, hidden_parents)
    )
    hidden_children: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for child, above in hidden_parents.items():
        for parent in above:
            hidden_children[parent].add(child)
    forest = _Forest(hidden, hidden_children, harness, solved)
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
        value = _visible_entry(agent, row, forest)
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
