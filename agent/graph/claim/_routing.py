# meiva:note
# A restart takes precedence over an interrupt and a forced compact. An
# already computed summary can still apply.

from dataclasses import dataclass
from typing import Literal

from agent.db import ClaimedInbound
from base.agents.messages.inbound import InboundKind

# meiva:link agent/graph/docs/graph.md
ClaimGoto = Literal["before_turn", "claim", "__end__", "init_context"]


@dataclass(frozen=True)
class Routing:
    has_restart: bool

    def is_winner(self, item: ClaimedInbound) -> bool:
        return item.kind != InboundKind.COMPACT_REQUEST or not self.has_restart

    @property
    def interrupt_applies(self) -> bool:
        return not self.has_restart


def resolve_routing(batch: list[ClaimedInbound]) -> Routing:
    if any(item.durable_lifecycle for item in batch) and (
        len(batch) != 1 or batch[0].kind != InboundKind.RESTART
    ):
        raise RuntimeError("durable restart dispatch requires its single accepted command")
    return Routing(any(item.kind == InboundKind.RESTART for item in batch))
