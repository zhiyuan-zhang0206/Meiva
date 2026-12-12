from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.cluster.authority.peer_contract.placement import PlacementLink

from ..owner_local import OwnerLocalWrites
from .evidence import HandoffAck, HandoffError, HandoffOffer, SignHandoff
from .files import HandoffTrees
from .receiver import HandoffReceiver
from .source import HandoffSource
from .state import HandoffNode

__all__ = ["HandoffAck", "HandoffError", "HandoffOffer", "HandoffTrees", "OwnerHandoff"]


@dataclass(frozen=True, slots=True, init=False)
class OwnerHandoff:
    source: HandoffSource
    receiver: HandoffReceiver

    def __init__(self, writes: OwnerLocalWrites, sign: SignHandoff) -> None:
        node = HandoffNode(writes.node)
        object.__setattr__(self, "source", HandoffSource(node, sign))
        object.__setattr__(self, "receiver", HandoffReceiver(node, sign))

    def freeze(self, agent: UUID, operation_key: str, target_node: str) -> None:
        self.source.freeze(agent, operation_key, target_node)

    def export(
        self,
        agent: UUID,
        operation_key: str,
        *,
        drained: Callable[[UUID], bool],
        trees: HandoffTrees,
    ) -> tuple[HandoffOffer, Path]:
        return self.source.export(agent, operation_key, drained=drained, trees=trees)

    def stage(self, offer: HandoffOffer, incoming_db: Path, *, trees: HandoffTrees) -> HandoffAck:
        return self.receiver.stage(offer, incoming_db, trees=trees)

    def grant(self, offer: HandoffOffer, ack: HandoffAck) -> PlacementLink:
        return self.source.grant(offer, ack)

    def activate(
        self, offer: HandoffOffer, grant: PlacementLink, *, trees: HandoffTrees
    ) -> tuple[PlacementLink, ...]:
        return self.receiver.activate(offer, grant, trees=trees)
