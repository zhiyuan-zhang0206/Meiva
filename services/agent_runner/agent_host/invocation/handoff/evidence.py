from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.agents.inbox.owner_write import OperationKey
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
    check_signature,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Signature = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
SignHandoff = Callable[[bytes], bytes]


class HandoffError(PeerContractError): ...


class HandoffCut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    cluster: str
    agent: UUID
    source: str
    target: str
    generation: Annotated[int, Field(ge=0, lt=MAX_SEQ)]
    placement: Digest
    operation_key: str
    database: Digest
    workspace: Digest
    provider: Digest

    def model_post_init(self, __context: object) -> None:
        _ = parse_agent_uuid(self.agent)
        _ = OperationKey(self.operation_key)
        if self.source == self.target:
            raise HandoffError("handoff requires different source and target nodes")


class HandoffOffer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    cut: HandoffCut
    signature: Signature

    def digest(self) -> str:
        return body_digest(_offer_payload(self.cut) + bytes.fromhex(self.signature))


class HandoffAck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    offer: Digest
    signature: Signature


def _offer_payload(cut: HandoffCut) -> bytes:
    return canonical_json({"domain": "meiva.handoff-offer.v1", "cut": cut.model_dump(mode="json")})


def _ack_payload(offer: HandoffOffer) -> bytes:
    return canonical_json({"domain": "meiva.handoff-ack.v1", "offer": offer.digest()})


def sign_offer(trust: ClusterTrust, cut: HandoffCut, sign: SignHandoff) -> HandoffOffer:
    offer = HandoffOffer(cut=cut, signature=sign(_offer_payload(cut)).hex())
    verify_offer(trust, offer)
    return offer


def verify_offer(trust: ClusterTrust, offer: HandoffOffer) -> None:
    cut = offer.cut
    if cut.cluster != trust.cluster_id:
        raise HandoffError("handoff offer belongs to another cluster")
    _ = trust.require_active(cut.target)
    check_signature(
        trust.verify,
        trust.require_active(cut.source),
        _offer_payload(cut),
        bytes.fromhex(offer.signature),
    )


def sign_ack(trust: ClusterTrust, offer: HandoffOffer, sign: SignHandoff) -> HandoffAck:
    ack = HandoffAck(offer=offer.digest(), signature=sign(_ack_payload(offer)).hex())
    verify_ack(trust, offer, ack)
    return ack


def verify_ack(trust: ClusterTrust, offer: HandoffOffer, ack: HandoffAck) -> None:
    if ack.offer != offer.digest():
        raise HandoffError("handoff ACK is for another offer")
    check_signature(
        trust.verify,
        trust.require_active(offer.cut.target),
        _ack_payload(offer),
        bytes.fromhex(ack.signature),
    )


def unsigned_grant(cut: HandoffCut) -> PlacementLink:
    return PlacementLink(
        cut.cluster,
        cut.agent,
        cut.generation + 1,
        cut.target,
        LinkKind.HANDOFF,
        cut.placement,
        cut.source,
        b"",
    )
