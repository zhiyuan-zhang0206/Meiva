# meiva:link base/cluster/docs/peer-contract.md

from typing import Annotated, NotRequired, Protocol, TypedDict
from uuid import UUID

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.publication_feed import (
    PublicationFeedGrant,
    PublicationFeedRequest,
)
from base.cluster.authority.peer_contract.publication_read_ack import PublicationReadAck
from base.cluster.authority.peer_contract.trust import (
    ED25519_SIGNATURE_BYTES,
    AgentNumbering,
    MembershipDocument,
    NodeKey,
    PeerContractError,
    PeerRequest,
)
from base.cluster.authority.peer_contract.user_origin import ReadStateAction, UserOriginRequest

__all__ = [
    "PeerWireError",
    "decode_membership_document",
    "decode_peer_request",
    "decode_placement_link",
    "decode_publication_feed_request",
    "decode_publication_read_ack",
    "decode_user_origin_request",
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


@with_config(ConfigDict(extra="forbid", strict=True))
class _UserOriginPayload(TypedDict):
    domain: str
    cluster: str
    ingress: str
    audience: str
    principal_kind: str
    principal_subject: str
    target: UUID
    routed_generation: _Generation
    action: ReadStateAction
    operation_key: str
    body: _Digest
    membership_version: _Revision
    membership_digest: _Digest


@with_config(ConfigDict(extra="forbid", strict=True))
class _PublicationReadAckPayload(TypedDict):
    domain: str
    cluster: str
    owner: str
    ingress: str
    target: UUID
    generation: _Generation
    request: _Digest
    result: _Digest


@with_config(ConfigDict(extra="forbid", strict=True))
class _PublicationFeedGrantPayload(TypedDict):
    domain: str
    action: str
    cluster: str
    ingress: str
    membership_version: _Revision
    membership_digest: _Digest


@with_config(ConfigDict(extra="forbid", strict=True))
class _PublicationFeedRequestPayload(_PublicationFeedGrantPayload):
    audience: str
    principal_kind: str
    principal_subject: str
    target: UUID
    routed_generation: _Generation
    query: _Digest


_MEMBERSHIP: TypeAdapter[_MembershipPayload] = TypeAdapter(_MembershipPayload)
_PLACEMENT: TypeAdapter[_PlacementPayload] = TypeAdapter(_PlacementPayload)
_PEER: TypeAdapter[_PeerPayload] = TypeAdapter(_PeerPayload)
_USER_ORIGIN: TypeAdapter[_UserOriginPayload] = TypeAdapter(_UserOriginPayload)
_PUBLICATION_READ_ACK: TypeAdapter[_PublicationReadAckPayload] = TypeAdapter(
    _PublicationReadAckPayload
)
_PUBLICATION_FEED_GRANT: TypeAdapter[_PublicationFeedGrantPayload] = TypeAdapter(
    _PublicationFeedGrantPayload
)
_PUBLICATION_FEED_REQUEST: TypeAdapter[_PublicationFeedRequestPayload] = TypeAdapter(
    _PublicationFeedRequestPayload
)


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
            owner_node=raw["owner"],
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


def decode_user_origin_request(payload: bytes, signature: bytes) -> UserOriginRequest:
    raw = _decode(_USER_ORIGIN, payload, signature)
    return _require_canonical(
        payload,
        UserOriginRequest(
            cluster_id=raw["cluster"],
            ingress_node=raw["ingress"],
            audience_node=raw["audience"],
            principal_kind=raw["principal_kind"],
            principal_subject=raw["principal_subject"],
            target_agent=raw["target"],
            routed_generation=raw["routed_generation"],
            action=raw["action"],
            operation_key=raw["operation_key"],
            body_digest=raw["body"],
            membership_version=raw["membership_version"],
            membership_digest=raw["membership_digest"],
            signature=bytes(signature),
        ),
    )


def decode_publication_read_ack(payload: bytes, signature: bytes) -> PublicationReadAck:
    raw = _decode(_PUBLICATION_READ_ACK, payload, signature)
    return _require_canonical(
        payload,
        PublicationReadAck(
            cluster_id=raw["cluster"],
            owner_node=raw["owner"],
            ingress_node=raw["ingress"],
            target_agent=raw["target"],
            generation=raw["generation"],
            request_digest=raw["request"],
            result_digest=raw["result"],
            signature=bytes(signature),
        ),
    )


def _decode_publication_feed_grant(payload: bytes, signature: bytes) -> PublicationFeedGrant:
    raw = _decode(_PUBLICATION_FEED_GRANT, payload, signature)
    return _require_canonical(
        payload,
        PublicationFeedGrant(
            cluster_id=raw["cluster"],
            ingress_node=raw["ingress"],
            membership_version=raw["membership_version"],
            membership_digest=raw["membership_digest"],
            signature=bytes(signature),
        ),
    )


def decode_publication_feed_request(
    payload: bytes, signature: bytes, *, grant_payload: bytes, grant_signature: bytes
) -> PublicationFeedRequest:
    raw = _decode(_PUBLICATION_FEED_REQUEST, payload, signature)
    grant = _decode_publication_feed_grant(grant_payload, grant_signature)
    return _require_canonical(
        payload,
        PublicationFeedRequest(
            grant=grant,
            audience_node=raw["audience"],
            principal_kind=raw["principal_kind"],
            principal_subject=raw["principal_subject"],
            target_agent=raw["target"],
            routed_generation=raw["routed_generation"],
            query_digest=raw["query"],
            signature=bytes(signature),
        ),
    )
