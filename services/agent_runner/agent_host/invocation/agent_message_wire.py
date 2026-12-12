from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.placement import PlacementLink
from base.cluster.authority.peer_contract.trust import (
    PeerContractError,
    PeerRequest,
    body_digest,
    canonical_json,
)

INBOX_ACCEPT = "inbox.accept"
INBOX_ACK = "inbox.ack"
INBOX_REDIRECT = "inbox.redirect"
MAX_AGENT_MESSAGE_BODY_BYTES = 256 * 1024

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PeerInbound(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent: str
    routed_generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None

    def inbound(self, principal: OriginPrincipal) -> InboundRequest:
        return InboundRequest(
            parse_agent_uuid(self.agent),
            self.routed_generation,
            principal,
            OperationKey(self.operation_key),
            self.kind,
            self.content,
            self.payload_json,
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
    receipt_generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    inbox_id: Annotated[int, Field(gt=0, le=MAX_SEQ)]

    def body(self) -> bytes:
        return self.model_dump_json().encode()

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
    envelope: PeerRequest
    body: bytes
    placement: tuple[PlacementLink, ...] = ()

    @property
    def attempt_digest(self) -> str:
        return body_digest(self.envelope.signing_bytes() + self.envelope.signature)


@dataclass(frozen=True, slots=True)
class AgentMessageScope:
    cluster: str
    sender: str
    audience: str
    agent: UUID
    generation: int


def signed_message_packet(
    sign: Callable[[bytes], bytes],
    scope: AgentMessageScope,
    *,
    action: str,
    body: bytes,
    placement: tuple[PlacementLink, ...] = (),
) -> AgentMessagePacket:
    unsigned = PeerRequest(
        scope.cluster,
        scope.sender,
        scope.audience,
        scope.agent,
        scope.generation,
        action,
        body_digest(body),
        b"",
    )
    return AgentMessagePacket(
        replace(unsigned, signature=sign(unsigned.signing_bytes())), body, placement
    )


def redirect_body(attempt: AgentMessagePacket, placement: tuple[PlacementLink, ...]) -> bytes:
    evidence = [body_digest(link.signing_bytes() + link.signature) for link in placement]
    return canonical_json({"attempt": attempt.attempt_digest, "placement": evidence})
