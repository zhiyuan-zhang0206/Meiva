from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from base.agents.inbox.owner_write import (
    DeliveryReceipt,
    DeliveryResult,
    InboundRequest,
    Insert,
    OwnerFacts,
    decide_inbound,
    require_inbound_authority,
)
from base.cluster.authority.peer_contract.authority import AuthorityStatus

__all__ = ["FakeOwnerInboxWriter", "RecordingWake"]


@dataclass(slots=True)
class FakeOwnerInboxWriter:
    agent: uuid.UUID = field(default_factory=lambda: uuid.UUID(int=0))
    generation: int = 0
    status: AuthorityStatus = AuthorityStatus.ACTIVE
    authorized: bool = True
    log: list[str] = field(default_factory=list)
    receipts: dict[tuple[str, str], DeliveryReceipt] = field(default_factory=dict)
    inbox: list[InboundRequest] = field(default_factory=list)

    def accept(self, request: InboundRequest) -> DeliveryResult:
        slot = (request.principal.value, request.operation_key.value)
        facts = OwnerFacts(self.agent, self.generation, self.status, self.authorized)
        generation = require_inbound_authority(request, facts=facts)
        decision = decide_inbound(self.receipts.get(slot), request, owner_generation=generation)
        if not isinstance(decision, Insert):
            self.log.append("replay")
            return DeliveryResult(decision.receipt, inserted=False)
        self.inbox.append(request)
        receipt = DeliveryReceipt(
            agent=request.agent,
            generation=self.generation,
            principal=request.principal,
            operation_key=request.operation_key,
            digest=decision.digest,
            inbox_id=len(self.inbox),
        )
        self.receipts[slot] = receipt
        self.log.append("commit")
        return DeliveryResult(receipt, inserted=True)


@dataclass(slots=True)
class RecordingWake:
    log: list[str]

    def wake(self, agent: uuid.UUID) -> None:
        _ = agent
        self.log.append("wake")
