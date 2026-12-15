# meiva:link base/cluster/docs/peer-contract.md

from typing import Annotated, NotRequired, Protocol, TypedDict
from uuid import UUID

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.trust import (
    ED25519_SIGNATURE_BYTES,
    AgentNumbering,
    MembershipDocument,
    NodeKey,
    PeerContractError,
    PeerRequest,
)

__all__ = [
    "PeerWireError",
    "decode_membership_document",
    "decode_peer_request",
    "decode_placement_link",
]


class PeerWireError(PeerContractError): ...


_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Revision = Annotated[int, Field(gt=0, le=MAX_SEQ)]
_Generation = Annotated[int, Field(ge=0, le=MAX_SEQ)]


@with_config(ConfigDict(extra="forbid", strict=True))
class _AgentNumbering(TypedDict):
    source_sha256: _Digest
    frozen_maximum: _Generation
    slots: list[tuple[str, int]]


@with_config(ConfigDict(extra="forbid", strict=True))
class _MembershipPayload(TypedDict):
    domain: str
    cluster: str
    version: _Revision
    previous: _Digest | None
    nodes: list[tuple[str, _Digest]]
    revoked: list[str]
    user_read_state_ingress: list[str]
    agent_numbering: NotRequired[_AgentNumbering]


@with_config(ConfigDict(extra="forbid", strict=True))
class _PlacementPayload(TypedDict):
    domain: str
    cluster: str
    agent: UUID
    generation: _Generation
    # domain-owner-ok: wire key "owner" is frozen in v1 signed meiva.placement.v1 payloads
    owner: str
    kind: LinkKind
    previous: _Digest | None
    signer: str


@with_config(ConfigDict(extra="forbid", strict=True))
class _PeerPayload(TypedDict):
    domain: str
    cluster: str
    sender: str
    audience: str
    agent: UUID
    generation: _Generation
    action: str
    body: _Digest


_MEMBERSHIP: TypeAdapter[_MembershipPayload] = TypeAdapter(_MembershipPayload)
_PLACEMENT: TypeAdapter[_PlacementPayload] = TypeAdapter(_PlacementPayload)
_PEER: TypeAdapter[_PeerPayload] = TypeAdapter(_PeerPayload)


class _SignedPayload(Protocol):
    def signing_bytes(self) -> bytes: ...


def _decode[T](adapter: TypeAdapter[T], payload: bytes, signature: bytes) -> T:
    if len(signature) != ED25519_SIGNATURE_BYTES:
        raise PeerWireError("an Ed25519 signature must be 64 bytes")
    try:
        return adapter.validate_json(payload)
    except ValidationError as exc:
        raise PeerWireError("invalid signed peer payload") from exc


def _require_canonical[T: _SignedPayload](payload: bytes, record: T) -> T:
    if payload != record.signing_bytes():
        raise PeerWireError("signed peer payload is not canonical")
    return record


def decode_membership_document(payload: bytes, signature: bytes) -> MembershipDocument:
    raw = _decode(_MEMBERSHIP, payload, signature)
    try:
        nodes = tuple(NodeKey(node, bytes.fromhex(key)) for node, key in raw["nodes"])
        fields = raw.get("agent_numbering")
        numbering = (
            None
            if fields is None
            else AgentNumbering(
                fields["source_sha256"], fields["frozen_maximum"], tuple(fields["slots"])
            )
        )
    except PeerContractError as exc:
        raise PeerWireError("invalid enrolled node in signed membership") from exc
    return _require_canonical(
        payload,
        MembershipDocument(
            cluster_id=raw["cluster"],
            version=raw["version"],
            previous_digest=raw["previous"],
            nodes=nodes,
            revoked=frozenset(raw["revoked"]),
            user_read_state_ingress=frozenset(raw["user_read_state_ingress"]),
            signature=bytes(signature),
            agent_numbering=numbering,
        ),
    )


def decode_placement_link(payload: bytes, signature: bytes) -> PlacementLink:
    raw = _decode(_PLACEMENT, payload, signature)
    return _require_canonical(
        payload,
        PlacementLink(
            cluster_id=raw["cluster"],
            agent=raw["agent"],
            generation=raw["generation"],
            host_node=raw["owner"],
            kind=raw["kind"],
            previous_digest=raw["previous"],
            signer=raw["signer"],
            signature=bytes(signature),
        ),
    )


def decode_peer_request(payload: bytes, signature: bytes) -> PeerRequest:
    raw = _decode(_PEER, payload, signature)
    return _require_canonical(
        payload,
        PeerRequest(
            cluster_id=raw["cluster"],
            sender_node=raw["sender"],
            audience_node=raw["audience"],
            agent=raw["agent"],
            generation=raw["generation"],
            action=raw["action"],
            body_digest=raw["body"],
            signature=bytes(signature),
        ),
    )
