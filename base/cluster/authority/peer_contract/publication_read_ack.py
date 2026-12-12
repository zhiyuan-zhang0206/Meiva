# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Callable
from dataclasses import InitVar, dataclass, field, replace
from typing import Final
from uuid import UUID

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.trust import (
    ED25519_SIGNATURE_BYTES,
    ClusterTrust,
    InvalidSignatureError,
    PeerContractError,
    WrongClusterError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    user_origin_attempt_digest,
)

__all__ = [
    "PublicationReadAck",
    "PublicationReadAckScopeError",
    "PublicationReadAttempt",
    "VerifiedPublicationReadAck",
    "sign_publication_read_ack",
    "verify_publication_read_ack",
]

_DOMAIN: Final = "meiva.publication-read-ack.v1"
_VERIFIED: Final = object()


class PublicationReadAckScopeError(PeerContractError): ...


@dataclass(frozen=True, slots=True)
class PublicationReadAttempt:
    ingress_node: str
    owner_node: str
    target_agent: UUID
    generation: int
    request_digest: str


@dataclass(frozen=True, slots=True)
class PublicationReadAck:
    cluster_id: str
    owner_node: str
    ingress_node: str
    target_agent: UUID
    generation: int
    request_digest: str
    result_digest: str
    signature: bytes = field(repr=False)

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _DOMAIN,
                "cluster": self.cluster_id,
                "owner": self.owner_node,
                "ingress": self.ingress_node,
                "target": str(self.target_agent),
                "generation": self.generation,
                "request": self.request_digest,
                "result": self.result_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class VerifiedPublicationReadAck:
    ack: PublicationReadAck
    result: bytes = field(repr=False)
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError("VerifiedPublicationReadAck must come from verify_publication_read_ack")


def sign_publication_read_ack(
    proof: AuthorizedUserOrigin, result: bytes, *, sign: Callable[[bytes], bytes]
) -> PublicationReadAck:
    request = proof.request
    ack = PublicationReadAck(
        cluster_id=request.cluster_id,
        owner_node=request.audience_node,
        ingress_node=request.ingress_node,
        target_agent=request.target_agent,
        generation=request.routed_generation,
        request_digest=user_origin_attempt_digest(request),
        result_digest=body_digest(result),
        signature=b"",
    )
    signature = bytes(sign(ack.signing_bytes()))
    if len(signature) != ED25519_SIGNATURE_BYTES:
        raise InvalidSignatureError("an Ed25519 signature must be 64 bytes")
    return replace(ack, signature=signature)


def verify_publication_read_ack(
    trust: ClusterTrust,
    ack: PublicationReadAck,
    *,
    expected: PublicationReadAttempt,
    result: bytes,
) -> VerifiedPublicationReadAck:
    if type(ack) is not PublicationReadAck:
        raise PublicationReadAckScopeError("response must carry a signed publication read ACK")
    if ack.cluster_id != trust.cluster_id:
        raise WrongClusterError("publication read ACK belongs to another cluster")
    if type(ack.generation) is not int or not 0 <= ack.generation <= MAX_SEQ:
        raise PublicationReadAckScopeError("publication read ACK has an invalid owner generation")
    attempt = PublicationReadAttempt(
        ack.ingress_node, ack.owner_node, ack.target_agent, ack.generation, ack.request_digest
    )
    if attempt != expected:
        raise PublicationReadAckScopeError("publication read ACK belongs to another attempt")
    key = trust.require_active(expected.owner_node)
    check_signature(trust.verify, key, ack.signing_bytes(), ack.signature)
    verified_result = bytes(result)
    if ack.result_digest != body_digest(verified_result):
        raise InvalidSignatureError("publication read result does not match the signed digest")
    return VerifiedPublicationReadAck(ack, verified_result, _VERIFIED)
