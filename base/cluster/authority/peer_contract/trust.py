# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import InitVar, dataclass, field
from typing import Final

from base.api_contracts.runtime_event import MAX_SEQ

__all__ = [
    "ED25519_SIGNATURE_BYTES",
    "OPERATOR",
    "AgentNumbering",
    "AuthenticatedPeer",
    "ClusterTrust",
    "InvalidSignatureError",
    "MembershipConflictError",
    "MembershipDocument",
    "MembershipGapError",
    "MembershipRevision",
    "NodeKey",
    "PeerContractError",
    "PeerRequest",
    "RevokedNodeError",
    "SignatureVerifier",
    "StaleMembershipError",
    "UnknownNodeError",
    "UserIngressNotAuthorizedError",
    "WrongClusterError",
    "authenticate_peer",
    "body_digest",
    "canonical_json",
    "check_signature",
    "verify_membership",
]

ED25519_SIGNATURE_BYTES: Final = 64
OPERATOR: Final = "operator"
_VERIFIED: Final = object()
_MEMBERSHIP_DOMAIN: Final = "meiva.membership.v1"
_INITIAL_MEMBERSHIP_VERSION: Final = 1
_REQUEST_DOMAIN: Final = "meiva.peer-request.v1"
_ED25519_KEY_BYTES: Final = 32
_AGENT_NUMBER_SLOTS: Final = 16
_DIGEST: Final = re.compile(r"[a-f0-9]{64}")
_NODE_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

SignatureVerifier = Callable[[bytes, bytes, bytes], bool]


class PeerContractError(ValueError): ...


class InvalidSignatureError(PeerContractError): ...


class WrongClusterError(PeerContractError): ...


class UnknownNodeError(PeerContractError): ...


class UserIngressNotAuthorizedError(PeerContractError): ...


class RevokedNodeError(PeerContractError): ...


class StaleMembershipError(PeerContractError): ...


class MembershipConflictError(PeerContractError): ...


class MembershipGapError(PeerContractError): ...


def canonical_json(document: dict[str, object]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def check_signature(
    verify: SignatureVerifier, public_key: bytes, message: bytes, signature: bytes
) -> None:
    if not verify(public_key, message, signature):
        raise InvalidSignatureError("signature does not verify")


@dataclass(frozen=True, slots=True)
class NodeKey:
    node_id: str
    public_key: bytes

    def __post_init__(self) -> None:
        if not _NODE_ID.fullmatch(self.node_id):
            raise PeerContractError("node id is not a valid token")
        if len(self.public_key) != _ED25519_KEY_BYTES:
            raise PeerContractError("an Ed25519 public key is 32 bytes")


@dataclass(frozen=True, slots=True)
class AgentNumbering:
    source_sha256: str
    frozen_maximum: int
    slots: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        assignments = dict(self.slots)
        if (
            not _DIGEST.fullmatch(self.source_sha256)
            or type(self.frozen_maximum) is not int
            or not 0 <= self.frozen_maximum < MAX_SEQ
        ):
            raise PeerContractError("Agent numbering requires a frozen cut and valid maximum")
        if (
            not assignments
            or len(assignments) != len(self.slots)
            or len(set(assignments.values())) != len(assignments)
            or any(
                not _NODE_ID.fullmatch(node)
                or type(slot) is not int
                or not 0 <= slot < _AGENT_NUMBER_SLOTS
                for node, slot in self.slots
            )
        ):
            raise PeerContractError(
                "Agent numbering slots must be disjoint enrolled node assignments"
            )
        object.__setattr__(self, "slots", tuple(sorted(self.slots)))

    def wire_fields(self) -> dict[str, object]:
        return {
            "source_sha256": self.source_sha256,
            "frozen_maximum": self.frozen_maximum,
            "slots": sorted(self.slots),
        }

    def alias(self, node: str, ordinal: int) -> int:
        slot = dict(self.slots).get(node)
        if slot is None or type(ordinal) is not int or ordinal < 0:
            raise PeerContractError("Agent number requires an assigned slot and valid ordinal")
        alias = self.frozen_maximum + 1 + slot + _AGENT_NUMBER_SLOTS * ordinal
        if alias > MAX_SEQ:
            raise PeerContractError("Agent number slot is exhausted")
        return alias


@dataclass(frozen=True, slots=True)
class MembershipDocument:
    cluster_id: str
    version: int
    previous_digest: str | None
    nodes: tuple[NodeKey, ...]
    revoked: frozenset[str]
    user_read_state_ingress: frozenset[str]
    signature: bytes
    agent_numbering: AgentNumbering | None = None

    def signing_bytes(self) -> bytes:
        fields: dict[str, object] = {
            "domain": _MEMBERSHIP_DOMAIN,
            "cluster": self.cluster_id,
            "version": self.version,
            "previous": self.previous_digest,
            "nodes": sorted([n.node_id, n.public_key.hex()] for n in self.nodes),
            "revoked": sorted(self.revoked),
            "user_read_state_ingress": sorted(self.user_read_state_ingress),
        }
        if self.agent_numbering is not None:
            fields["agent_numbering"] = self.agent_numbering.wire_fields()
        return canonical_json(fields)


@dataclass(frozen=True, slots=True)
class MembershipRevision:
    cluster_id: str
    version: int
    digest: str
    keys: tuple[NodeKey, ...]
    retired_keys: frozenset[NodeKey]
    agent_numbering: AgentNumbering | None = None


@dataclass(frozen=True, slots=True)
class ClusterTrust:
    revision: MembershipRevision
    operator_key: bytes
    revoked: frozenset[str]
    user_read_state_ingress: frozenset[str]
    verify: SignatureVerifier = field(repr=False, compare=False)
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError("ClusterTrust must come from verify_membership")

    @property
    def cluster_id(self) -> str:
        return self.revision.cluster_id

    def key_of(self, node_id: str) -> bytes:
        for node in self.revision.keys:
            if node.node_id == node_id:
                return node.public_key
        raise UnknownNodeError(f"node {node_id!r} is not enrolled")

    def require_active(self, node_id: str) -> bytes:
        key = self.key_of(node_id)
        if node_id in self.revoked:
            raise RevokedNodeError(f"node {node_id!r} is revoked")
        return key

    def require_user_read_state_ingress(self, node_id: str) -> bytes:
        key = self.require_active(node_id)
        if node_id not in self.user_read_state_ingress:
            raise UserIngressNotAuthorizedError(
                f"node {node_id!r} is not authorized to attest user read-state requests"
            )
        return key


def verify_membership(
    *,
    cluster_id: str,
    operator_key: bytes,
    document: MembershipDocument,
    held: MembershipRevision | None,
    verify: SignatureVerifier,
) -> ClusterTrust:
    if document.cluster_id != cluster_id or (held is not None and held.cluster_id != cluster_id):
        raise WrongClusterError("membership belongs to another cluster")
    if type(document.version) is not int or document.version < _INITIAL_MEMBERSHIP_VERSION:
        raise PeerContractError("membership version must be a positive integer")
    signed = document.signing_bytes()
    check_signature(verify, operator_key, signed, document.signature)
    digest = body_digest(signed)
    _check_revision(held, document, digest)
    retired_keys = _retired_member_keys(document, held)
    _check_numbering(document, held, retired_keys)
    if not document.user_read_state_ingress <= {node.node_id for node in document.nodes}:
        raise UnknownNodeError("user read-state ingress includes an unenrolled node")
    return ClusterTrust(
        revision=MembershipRevision(
            cluster_id=cluster_id,
            version=document.version,
            digest=digest,
            keys=tuple(sorted(document.nodes, key=lambda node: node.node_id)),
            retired_keys=retired_keys,
            agent_numbering=document.agent_numbering,
        ),
        operator_key=operator_key,
        revoked=document.revoked,
        user_read_state_ingress=document.user_read_state_ingress,
        verify=verify,
        _verified=_VERIFIED,
    )


def _check_numbering(
    document: MembershipDocument, held: MembershipRevision | None, retired: frozenset[NodeKey]
) -> None:
    prior = None if held is None else held.agent_numbering
    offered = document.agent_numbering
    if prior is not None and (
        offered is None
        or offered.source_sha256 != prior.source_sha256
        or offered.frozen_maximum != prior.frozen_maximum
        or not set(prior.slots) <= set(offered.slots)
    ):
        raise PeerContractError("Membership cannot remove or reassign an Agent number slot")
    if offered is not None:
        known = {node.node_id for node in (*document.nodes, *retired)}
        if any(node not in known for node, _ in offered.slots):
            raise UnknownNodeError("Agent numbering includes an unenrolled node")


def _check_revision(
    held: MembershipRevision | None, document: MembershipDocument, digest: str
) -> None:
    version = document.version
    if held is not None:
        if version < held.version:
            raise StaleMembershipError(f"membership v{version} is older than held v{held.version}")
        if version == held.version:
            if digest != held.digest:
                raise MembershipConflictError(
                    f"membership v{version} differs from the held document"
                )
            return

    expected_version = _INITIAL_MEMBERSHIP_VERSION if held is None else held.version + 1
    if version != expected_version:
        raise MembershipGapError(f"expected membership v{expected_version}, got v{version}")
    expected_parent = None if held is None else held.digest
    if document.previous_digest != expected_parent:
        raise MembershipConflictError(f"membership v{version} does not extend the held history")


def _retired_member_keys(
    document: MembershipDocument, held: MembershipRevision | None
) -> frozenset[NodeKey]:
    offered = {node.node_id: node.public_key for node in document.nodes}
    if len(offered) != len(document.nodes):
        raise PeerContractError("membership repeats a node id")
    if len(set(offered.values())) != len(offered):
        raise PeerContractError("membership shares a public key across node ids")

    retired: dict[bytes, NodeKey] = {}
    if held is not None:
        retired.update((node.public_key, node) for node in held.retired_keys)
        retired.update(
            (node.public_key, node)
            for node in held.keys
            if offered.get(node.node_id) != node.public_key
        )
    for node in document.nodes:
        retired_node = retired.get(node.public_key)
        if node.node_id in document.revoked:
            if retired_node is not None and retired_node.node_id != node.node_id:
                raise PeerContractError("membership changes the node id of a retired public key")
            retired[node.public_key] = node
        elif retired_node is not None:
            raise RevokedNodeError(f"node {node.node_id!r} claims a retired public key")
    return frozenset(retired.values())


@dataclass(frozen=True, slots=True)
class PeerRequest:
    cluster_id: str
    sender_node: str
    audience_node: str
    agent: uuid.UUID
    generation: int
    action: str
    body_digest: str
    signature: bytes

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _REQUEST_DOMAIN,
                "cluster": self.cluster_id,
                "sender": self.sender_node,
                "audience": self.audience_node,
                "agent": str(self.agent),
                "generation": self.generation,
                "action": self.action,
                "body": self.body_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class AuthenticatedPeer:
    membership: MembershipRevision
    node_id: str
    audience_node: str
    agent: uuid.UUID
    generation: int
    action: str
    body_digest: str
    body: bytes = field(repr=False)
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError("AuthenticatedPeer must come from authenticate_peer")

    @property
    def cluster_id(self) -> str:
        return self.membership.cluster_id


def authenticate_peer(
    trust: ClusterTrust, request: PeerRequest, *, audience_node: str, action: str, body: bytes
) -> AuthenticatedPeer:
    if request.cluster_id != trust.cluster_id:
        raise WrongClusterError("request belongs to another cluster")
    if request.audience_node != audience_node or request.action != action:
        raise PeerContractError("request is addressed to another node or action")
    if type(request.generation) is not int or request.generation < 0:
        raise PeerContractError("request origin generation must be a nonnegative integer")
    body = bytes(body)
    if request.body_digest != body_digest(body):
        raise InvalidSignatureError("body does not match the signed digest")
    key = trust.require_active(request.sender_node)
    check_signature(trust.verify, key, request.signing_bytes(), request.signature)
    return AuthenticatedPeer(
        membership=trust.revision,
        node_id=request.sender_node,
        audience_node=request.audience_node,
        agent=request.agent,
        generation=request.generation,
        action=request.action,
        body_digest=request.body_digest,
        body=body,
        _verified=_VERIFIED,
    )
