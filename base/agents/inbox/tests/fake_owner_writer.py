from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from base.agents.inbox.owner_write import (
    DeliveryReceipt,
    DeliveryResult,
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
    OwnerFacts,
    PlacementStatus,
    decide_inbound,
)

__all__ = ["FakeOwnerInboxWriter", "RecordingWake"]


@dataclass(slots=True)
class FakeOwnerInboxWriter:
    agent: uuid.UUID = field(default_factory=lambda: uuid.UUID(int=0))
    generation: int = 0
    status: PlacementStatus = PlacementStatus.ACTIVE
    authorized: bool = True
    log: list[str] = field(default_factory=list)
    receipts: dict[tuple[str, str], DeliveryReceipt] = field(default_factory=dict)
    inbox: list[InboundRequest] = field(default_factory=list)

    def accept(self, request: InboundRequest) -> DeliveryResult:
        slot = (request.principal.value, request.operation_key.value)
        facts = OwnerFacts(self.agent, self.generation, self.status, self.authorized)
        decision = decide_inbound(self.receipts.get(slot), request, facts=facts)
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

    def lookup(
        self, principal: OriginPrincipal, operation_key: OperationKey
    ) -> DeliveryReceipt | None:
        return self.receipts.get((principal.value, operation_key.value))


@dataclass(slots=True)
class RecordingWake:
    log: list[str]

    def wake(self, agent: uuid.UUID) -> None:
        _ = agent
        self.log.append("wake")
