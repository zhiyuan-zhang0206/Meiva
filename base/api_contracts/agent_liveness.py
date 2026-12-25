"""Pure recursive agent liveness derivation core.

Models the two orthogonal liveness axes across arbitrary agent/subagent graphs:
- ``working``: foreground execution on the node itself (LLM streaming, tool
  call streaming, or foreground tool call executing).
- ``active``: recursive fixed point across all descendants at every depth,
  whether or not the user sees them as rows. A harness's own sub-agent is a node
  like any other.

``active_descendants_count`` counts the distinct active descendants across the
node's entire subtree. It is the one descendant number a page shows, on every
row and heading. Shells and schedules are never summed: they belong to the node
that started them, and only make it and everything above it ``active``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

type AgentLivenessState = Literal["working", "active", "idle", "unavailable"]


def derive_state(*, reachable: bool, working: bool, active: bool) -> AgentLivenessState:
    """Summarize orthogonal reachability, working, and active flags into one state."""
    if not reachable:
        return "unavailable"
    if working:
        return "working"
    if active:
        return "active"
    return "idle"


@dataclass(frozen=True, slots=True)
class NodeActivityFacts[AgentKey: Hashable]:
    """Direct local activity facts and outgoing descendant links for one node."""

    agent_id: AgentKey
    reachable: bool = True
    working: bool = False
    shells: int = 0
    schedules: int = 0
    # Activity that is neither: nothing itemises it.
    background: bool = False
    children: tuple[AgentKey, ...] = ()


@dataclass(frozen=True, slots=True)
class DerivedLiveness:
    """Derived domain liveness of one node and the count of its active descendants."""

    reachable: bool
    working: bool
    active: bool
    state: AgentLivenessState
    active_descendants_count: int


def _index_nodes[AgentKey: Hashable](
    nodes: Mapping[AgentKey, NodeActivityFacts[AgentKey]] | Sequence[NodeActivityFacts[AgentKey]],
) -> dict[AgentKey, NodeActivityFacts[AgentKey]]:
    indexed: dict[AgentKey, NodeActivityFacts[AgentKey]] = {}
    if isinstance(nodes, Mapping):
        for key, facts in nodes.items():
            if key != facts.agent_id:
                raise ValueError(
                    f"node mapping key {key!r} does not match facts.agent_id {facts.agent_id!r}"
                )
            indexed[key] = facts
        return indexed
    for facts in nodes:
        if facts.agent_id in indexed:
            raise ValueError(f"duplicate agent_id {facts.agent_id!r} in liveness graph")
        indexed[facts.agent_id] = facts
    return indexed


def _build_edges[AgentKey: Hashable](
    by_id: Mapping[AgentKey, NodeActivityFacts[AgentKey]],
) -> tuple[dict[AgentKey, tuple[AgentKey, ...]], dict[AgentKey, list[AgentKey]]]:
    outgoing: dict[AgentKey, tuple[AgentKey, ...]] = {}
    reverse: dict[AgentKey, list[AgentKey]] = {agent_id: [] for agent_id in by_id}
    for agent_id, facts in by_id.items():
        neighbors: list[AgentKey] = []
        seen: set[AgentKey] = {agent_id}
        for target in facts.children:
            if target in by_id and target not in seen:
                seen.add(target)
                neighbors.append(target)
                reverse[target].append(agent_id)
        outgoing[agent_id] = tuple(neighbors)
    return outgoing, reverse


def _propagate_active[AgentKey: Hashable](
    by_id: Mapping[AgentKey, NodeActivityFacts[AgentKey]],
    reverse: Mapping[AgentKey, list[AgentKey]],
) -> set[AgentKey]:
    active: set[AgentKey] = {
        agent_id
        for agent_id, facts in by_id.items()
        if facts.working or facts.shells or facts.schedules or facts.background
    }
    queue: deque[AgentKey] = deque(active)
    while queue:
        child_id = queue.popleft()
        for parent_id in reverse[child_id]:
            if parent_id not in active:
                active.add(parent_id)
                queue.append(parent_id)
    return active


def _count_active_descendants[AgentKey: Hashable](
    root_id: AgentKey,
    outgoing: Mapping[AgentKey, tuple[AgentKey, ...]],
    active: set[AgentKey],
) -> int:
    """How many active descendants `root_id` has, each counted once."""
    # Active membership is upward-closed under reverse edges, so inactive nodes
    # cannot reach any active descendant and can be skipped without losing counts.
    if root_id not in active:
        return 0
    seen: set[AgentKey] = {root_id}
    queue: deque[AgentKey] = deque((root_id,))
    while queue:
        current = queue.popleft()
        for neighbor in outgoing[current]:
            if neighbor in seen or neighbor not in active:
                continue
            seen.add(neighbor)
            queue.append(neighbor)
    return len(seen) - 1


def derive_liveness_graph[AgentKey: Hashable](
    nodes: Mapping[AgentKey, NodeActivityFacts[AgentKey]] | Sequence[NodeActivityFacts[AgentKey]],
) -> dict[AgentKey, DerivedLiveness]:
    """Solve recursive agent liveness over an arbitrary directed graph (cycle-safe)."""
    by_id = _index_nodes(nodes)
    outgoing, reverse = _build_edges(by_id)
    active = _propagate_active(by_id, reverse)
    results: dict[AgentKey, DerivedLiveness] = {}
    for agent_id, facts in by_id.items():
        is_active = agent_id in active
        results[agent_id] = DerivedLiveness(
            reachable=facts.reachable,
            working=facts.working,
            active=is_active,
            state=derive_state(
                reachable=facts.reachable,
                working=facts.working,
                active=is_active,
            ),
            active_descendants_count=_count_active_descendants(agent_id, outgoing, active),
        )
    return results
