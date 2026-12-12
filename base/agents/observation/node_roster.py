# meiva:link docs/history/2026-12-12/node-roster-projection.md

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from base.agents.incarnation.identity import AgentDirectoryEntry, AliasStatus
from base.agents.observation.roster import AgentCard, AgentLineage, AgentRoster, RosterNodeState
from base.api_contracts.agent_contract import LivenessState
from base.cluster.authority.peer_contract.placement import PlacementPrefix


@dataclass(frozen=True, slots=True)
class PlacedAgentCard:
    placement: PlacementPrefix
    card: AgentCard


@dataclass(frozen=True, slots=True)
class NodeRosterSnapshot:
    watermark: int
    cards: tuple[PlacedAgentCard, ...]

    def __post_init__(self) -> None:
        if self.watermark < 0:
            raise ValueError("roster watermark must be non-negative")
        if len({entry.placement.agent for entry in self.cards}) != len(self.cards):
            raise ValueError("node roster snapshot repeats an agent UUID")


def advance_node_snapshot(
    retained: NodeRosterSnapshot | None, incoming: NodeRosterSnapshot
) -> NodeRosterSnapshot:
    if retained is None or incoming.watermark > retained.watermark:
        return incoming
    if incoming.watermark == retained.watermark and incoming != retained:
        raise ValueError("conflicting roster snapshots at one node watermark")
    return retained


@dataclass(frozen=True, slots=True)
class AuthorizedRosterSnapshot:
    directory: Sequence[AgentDirectoryEntry]
    placements: Mapping[UUID, PlacementPrefix]
    nodes: Mapping[str, NodeRosterSnapshot]
    reachability: Mapping[str, LivenessState]
    ancestors: Sequence[AgentLineage]


def _node_state(snapshot: AuthorizedRosterSnapshot, node: str) -> RosterNodeState:
    retained = snapshot.nodes.get(node)
    return RosterNodeState(
        watermark=str(retained.watermark) if retained is not None else None,
        liveness_state=snapshot.reachability.get(node, LivenessState.UNKNOWN),
    )


def _current_cards(
    snapshot: AuthorizedRosterSnapshot,
) -> dict[UUID, AgentCard]:
    return {
        placed.placement.agent: placed.card
        for node, retained in snapshot.nodes.items()
        for placed in retained.cards
        if placed.placement.owner_node == node
        and snapshot.placements.get(placed.placement.agent) == placed.placement
    }


def project_roster(snapshot: AuthorizedRosterSnapshot) -> AgentRoster:
    current = _current_cards(snapshot)
    nodes: dict[str, RosterNodeState] = {}
    cards: dict[UUID, AgentCard] = {}
    for entry in snapshot.directory:
        identity = entry.identity
        placement = snapshot.placements.get(identity.agent_uuid)
        if placement is None or (owner := placement.owner_node) is None:
            continue
        if owner not in nodes:
            nodes[owner] = _node_state(snapshot, owner)
        card = current.get(identity.agent_uuid)
        if card is None or not card.display_to_user:
            continue
        if identity.display_id is None or identity.alias_status is not AliasStatus.ACTIVE:
            continue
        cards[identity.agent_uuid] = card.model_copy(
            update={
                "agent_id": identity.display_id,
                "agent_uuid": identity.agent_uuid,
                "label": entry.label,
                "machine": owner,
                "liveness_state": nodes[owner].liveness_state,
            }
        )
    return AgentRoster(
        agents=sorted(cards.values(), key=lambda card: card.agent_id),
        ancestors=list(snapshot.ancestors),
        nodes=nodes,
    )
