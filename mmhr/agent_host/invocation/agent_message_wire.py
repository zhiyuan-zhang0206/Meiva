from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.conversation.inbox.inbox_delivery import (
    StrictInboxDelivery,
    delivery_argument,
)
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.runtime.agent.identity import parse_agent_uuid
from base.api_contracts.runtime.events import MAX_SEQ
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    MessageTooLargeError,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.trust import (
    PeerContractError,
    body_digest,
    canonical_json,
)

INBOX_ACCEPT = "inbox.accept"
# A node schedule's message; the packet's `agent` is the target, the sender node is the source.
INBOX_ACCEPT_NODE = "inbox.accept-node"
INBOX_ACK = "inbox.ack"
MAX_AGENT_MESSAGE_BODY_BYTES = 256 * 1024
MAX_AGENT_MESSAGE_PACKET_BYTES = 1024 * 1024

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PeerInbound(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent: str
    operation_key: str
    kind: InboxKind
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
            raise MessageTooLargeError("agent message exceeds the peer body limit")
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


class AgentMessagePacketEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sender: str
    audience: str
    agent: UUID7
    action: str
    body: str


def encode_agent_message(packet: AgentMessagePacket) -> bytes:
    raw = (
        AgentMessagePacketEnvelope(
            sender=packet.sender,
            audience=packet.audience,
            agent=packet.agent,
            action=packet.action,
            body=b64encode(packet.body).decode("ascii"),
        )
        .model_dump_json()
        .encode()
    )
    if len(raw) > MAX_AGENT_MESSAGE_PACKET_BYTES:
        raise PeerContractError("agent message peer packet exceeds the limit")
    return raw


def decode_agent_message(raw: bytes) -> AgentMessagePacket:
    if len(raw) > MAX_AGENT_MESSAGE_PACKET_BYTES:
        raise PeerContractError("agent message peer packet exceeds the limit")
    try:
        packet = AgentMessagePacketEnvelope.model_validate_json(raw)
        return AgentMessagePacket(
            packet.sender,
            packet.audience,
            packet.agent,
            packet.action,
            b64decode(packet.body, validate=True),
        )
    except ValueError as exc:
        raise PeerContractError("invalid agent message peer packet") from exc
