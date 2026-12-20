from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from meiva_meta_harness.cluster.authority.peer_contract.authority import AuthorityStatus
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryReceipt,
    DeliveryResult,
    HostFacts,
    InboundRequest,
    Insert,
    decide_inbound,
    require_inbound_authority,
)

__all__ = ["FakeHostInboxWriter"]


@dataclass(slots=True)
class FakeHostInboxWriter:
    agent: uuid.UUID = field(default_factory=lambda: uuid.UUID(int=0))
    status: AuthorityStatus | None = AuthorityStatus.ACTIVE
    authorized: bool = True
    log: list[str] = field(default_factory=list)
    receipts: dict[tuple[str, str], DeliveryReceipt] = field(default_factory=dict)
    inbox: list[InboundRequest] = field(default_factory=list)

    def accept(self, request: InboundRequest) -> DeliveryResult:
        slot = (request.principal.value, request.operation_key.value)
        facts = HostFacts(self.agent, self.status, self.authorized)
        require_inbound_authority(request, facts=facts)
        decision = decide_inbound(self.receipts.get(slot), request)
        if not isinstance(decision, Insert):
            self.log.append("replay")
            return DeliveryResult(decision.receipt, inserted=False)
        self.inbox.append(request)
        receipt = DeliveryReceipt(
            agent=request.agent,
            principal=request.principal,
            operation_key=request.operation_key,
            digest=decision.digest,
            inbox_id=len(self.inbox),
        )
        self.receipts[slot] = receipt
        self.log.append("commit")
        return DeliveryResult(receipt, inserted=True)
