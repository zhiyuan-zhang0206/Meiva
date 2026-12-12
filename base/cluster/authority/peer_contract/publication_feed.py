# meiva:link base/cluster/docs/peer-contract.md

import json
from dataclasses import InitVar, dataclass, field
from typing import Final
from uuid import UUID

from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    InvalidSignatureError,
    PeerContractError,
    StaleMembershipError,
    WrongClusterError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.host.boundary.untyped import object_of

__all__ = [
    "PublicationFeedGrant",
    "PublicationFeedQuery",
    "PublicationFeedRequest",
    "PublicationFeedScopeError",
    "VerifiedPublicationFeedRead",
    "verify_publication_feed_request",
]

_ACTION: Final = "publication.feed.read"
_GRANT_DOMAIN: Final = "meiva.publication-feed-grant.v1"
_REQUEST_DOMAIN: Final = "meiva.publication-feed-request.v1"
_MAX_PAGE_LIMIT: Final = 200
_VERIFIED: Final = object()


class PublicationFeedScopeError(PeerContractError): ...


@dataclass(frozen=True, slots=True)
class PublicationFeedQuery:
    pending: bool
    after_id: int
    limit: int
    newest: bool

    def __post_init__(self) -> None:
        if type(self.pending) is not bool or type(self.newest) is not bool:
            raise PublicationFeedScopeError("publication feed flags must be boolean")
        if type(self.after_id) is not int or not 0 <= self.after_id <= MAX_SEQ:
            raise PublicationFeedScopeError(
                "publication feed cursor is outside the signed int64 range"
            )
        if type(self.limit) is not int or not 1 <= self.limit <= _MAX_PAGE_LIMIT:
            raise PublicationFeedScopeError(
                "publication feed limit is outside the supported page range"
            )

    def canonical_bytes(self) -> bytes:
        return canonical_json(
            {
                "pending": self.pending,
                "after_id": self.after_id,
                "limit": self.limit,
                "newest": self.newest,
            }
        )


@dataclass(frozen=True, slots=True)
class PublicationFeedGrant:
    cluster_id: str
    ingress_node: str
    membership_version: int
    membership_digest: str
    signature: bytes = field(repr=False)

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _GRANT_DOMAIN,
                "action": _ACTION,
                "cluster": self.cluster_id,
                "ingress": self.ingress_node,
                "membership_version": self.membership_version,
                "membership_digest": self.membership_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class PublicationFeedRequest:
    grant: PublicationFeedGrant
    audience_node: str
    principal_kind: str
    principal_subject: str
    target_agent: UUID
    routed_generation: int
    query_digest: str
    signature: bytes = field(repr=False)

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _REQUEST_DOMAIN,
                "action": _ACTION,
                "cluster": self.grant.cluster_id,
                "ingress": self.grant.ingress_node,
                "audience": self.audience_node,
                "principal_kind": self.principal_kind,
                "principal_subject": self.principal_subject,
                "target": str(self.target_agent),
                "routed_generation": self.routed_generation,
                "membership_version": self.grant.membership_version,
                "membership_digest": self.grant.membership_digest,
                "query": self.query_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class VerifiedPublicationFeedRead:
    request: PublicationFeedRequest
    query: PublicationFeedQuery
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError(
                "VerifiedPublicationFeedRead must come from verify_publication_feed_request"
            )

    @property
    def principal(self) -> str:
        return f"{self.request.principal_kind}:{self.request.principal_subject}"


def verify_publication_feed_request(
    trust: ClusterTrust,
    request: PublicationFeedRequest,
    query_body: bytes,
    *,
    local_node: str,
    target_agent: UUID,
    authenticated_ingress_node: str | None,
) -> VerifiedPublicationFeedRead:
    if type(request) is not PublicationFeedRequest:
        raise PublicationFeedScopeError("request must carry a signed publication feed proof")
    grant = request.grant
    if type(grant) is not PublicationFeedGrant:
        raise PublicationFeedScopeError("request must carry the operator's publication feed grant")
    if grant.cluster_id != trust.cluster_id:
        raise WrongClusterError("publication feed proof belongs to another cluster")
    if not authenticated_ingress_node or authenticated_ingress_node != grant.ingress_node:
        raise PublicationFeedScopeError(
            "publication feed signer does not match the authenticated peer"
        )
    if (request.audience_node, request.target_agent) != (local_node, target_agent):
        raise PublicationFeedScopeError("publication feed proof targets another node or agent")
    if (request.principal_kind, request.principal_subject) != ("cluster", "administrator"):
        raise PublicationFeedScopeError("publication feed proof names an unsupported principal")
    if type(request.routed_generation) is not int or not 0 <= request.routed_generation <= MAX_SEQ:
        raise PublicationFeedScopeError("publication feed proof has an invalid owner generation")
    key = _verify_grant(trust, grant)
    _ = trust.require_active(local_node)
    check_signature(trust.verify, key, request.signing_bytes(), request.signature)
    query_body = bytes(query_body)
    if request.query_digest != body_digest(query_body):
        raise InvalidSignatureError("publication feed query does not match the signed digest")
    return VerifiedPublicationFeedRead(request, _decode_query(query_body), _VERIFIED)


def _verify_grant(trust: ClusterTrust, grant: PublicationFeedGrant) -> bytes:
    if type(grant.membership_version) is not int or (
        grant.membership_version,
        grant.membership_digest,
    ) != (
        trust.revision.version,
        trust.revision.digest,
    ):
        raise StaleMembershipError(
            "publication feed grant does not use the committed membership revision"
        )
    check_signature(trust.verify, trust.operator_key, grant.signing_bytes(), grant.signature)
    return trust.require_active(grant.ingress_node)


def _decode_query(query_body: bytes) -> PublicationFeedQuery:
    try:
        raw = object_of(json.loads, query_body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise PublicationFeedScopeError("publication feed query must be canonical JSON") from exc
    match raw:
        case {
            "pending": bool() as pending,
            "after_id": int() as after_id,
            "limit": int() as limit,
            "newest": bool() as newest,
        }:
            query = PublicationFeedQuery(pending, after_id, limit, newest)
        case _:
            raise PublicationFeedScopeError("invalid publication feed query")
    if query_body != query.canonical_bytes():
        raise PublicationFeedScopeError("publication feed query must be canonical")
    return query
