from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.inbox_delivery import StrictInboxDelivery, delivery_argument
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.trust import (
    PeerContractError,
    body_digest,
    canonical_json,
)

INBOX_ACCEPT = "inbox.accept"
# A node schedule's message; the packet's `agent` is the target, the sender node is the source.
INBOX_ACCEPT_NODE = "inbox.accept-node"
INBOX_ACK = "inbox.ack"
MAX_AGENT_MESSAGE_BODY_BYTES = 256 * 1024

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PeerInbound(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent: str
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None
    delivery: StrictInboxDelivery | None = None

    def inbound(self, principal: OriginPrincipal) -> InboundRequest:
        return InboundRequest(
            parse_agent_uuid(self.agent),
            principal,
            OperationKey(self.operation_key),
            self.kind,
            self.content,
            self.payload_json,
            **delivery_argument(self.delivery),
        )

    def body(self) -> bytes:
        body = self.model_dump_json().encode()
        if len(body) > MAX_AGENT_MESSAGE_BODY_BYTES:
            raise ValueError("agent message exceeds the peer body limit")
        return body


class AckBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt: Digest
    digest: Digest
    inbox_id: Annotated[int, Field(gt=0, le=MAX_SEQ)]

    def body(self) -> bytes:
        return self.model_dump_json(exclude_none=True).encode()

    @classmethod
    def decode(cls, body: bytes) -> AckBody:
        try:
            result = cls.model_validate_json(body)
        except ValidationError as exc:
            raise PeerContractError("invalid agent message acknowledgement") from exc
        if result.body() != body:
            raise PeerContractError("agent message acknowledgement is not canonical")
        return result


@dataclass(frozen=True, slots=True)
class AgentMessagePacket:
    """One request or reply on the Agent message peer route.

    The packet is not signed. The peer listener requires the cluster token, the receiving route
    requires `sender` to be another known cluster host, and the audience checks locally that it
    hosts the addressed Agent. `agent` is the source Agent of a request and the target Agent of a
    reply; a node's own request (`inbox.accept-node`) has no source Agent and names its target.
    """

    sender: str
    audience: str
    agent: UUID
    action: str
    body: bytes

    @property
    def attempt_digest(self) -> str:
        return body_digest(
            canonical_json(
                {
                    "sender": self.sender,
                    "audience": self.audience,
                    "agent": str(self.agent),
                    "action": self.action,
                    "body": body_digest(self.body),
                }
            )
        )
