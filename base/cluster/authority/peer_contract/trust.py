# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

__all__ = [
    "MINT",
    "OPERATOR",
    "AuthenticatedPeer",
    "ClusterTrust",
    "InvalidSignatureError",
    "MembershipDocument",
    "NodeKey",
    "PeerContractError",
    "PeerRequest",
    "RevokedNodeError",
    "SignatureVerifier",
    "StaleMembershipError",
    "UnknownNodeError",
    "WrongClusterError",
    "authenticate_peer",
    "body_digest",
    "canonical_json",
    "check_signature",
    "verify_membership",
]

OPERATOR: Final = "operator"
MINT: Final = object()
_MEMBERSHIP_DOMAIN: Final = "meiva.membership.v1"
_REQUEST_DOMAIN: Final = "meiva.peer-request.v1"
_ED25519_KEY_BYTES: Final = 32
_NODE_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

SignatureVerifier = Callable[[bytes, bytes, bytes], bool]


class PeerContractError(ValueError): ...


class InvalidSignatureError(PeerContractError): ...


class WrongClusterError(PeerContractError): ...


class UnknownNodeError(PeerContractError): ...


class RevokedNodeError(PeerContractError): ...


class StaleMembershipError(PeerContractError): ...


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
class MembershipDocument:
    cluster_id: str
    version: int
    nodes: tuple[NodeKey, ...]
    revoked: frozenset[str]
    signature: bytes

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _MEMBERSHIP_DOMAIN,
                "cluster": self.cluster_id,
                "version": self.version,
                "nodes": sorted([n.node_id, n.public_key.hex()] for n in self.nodes),
                "revoked": sorted(self.revoked),
            }
        )


@dataclass(frozen=True, slots=True)
class ClusterTrust:
    cluster_id: str
    operator_key: bytes
    version: int
    keys: tuple[NodeKey, ...]
    revoked: frozenset[str]
    verify: SignatureVerifier = field(repr=False, compare=False)
    mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mint is not MINT:
            raise TypeError("ClusterTrust is minted by verify_membership")

    def key_of(self, node_id: str) -> bytes:
        for node in self.keys:
            if node.node_id == node_id:
                return node.public_key
        raise UnknownNodeError(f"node {node_id!r} is not enrolled")

    def require_active(self, node_id: str) -> bytes:
        key = self.key_of(node_id)
        if node_id in self.revoked:
            raise RevokedNodeError(f"node {node_id!r} is revoked")
        return key


def verify_membership(
    *,
    cluster_id: str,
    operator_key: bytes,
    document: MembershipDocument,
    held_version: int | None,
    verify: SignatureVerifier,
) -> ClusterTrust:
    if document.cluster_id != cluster_id:
        raise WrongClusterError("membership belongs to another cluster")
    check_signature(verify, operator_key, document.signing_bytes(), document.signature)
    if held_version is not None and document.version < held_version:
        raise StaleMembershipError(
            f"membership v{document.version} is older than held v{held_version}"
        )
    return ClusterTrust(
        cluster_id=cluster_id,
        operator_key=operator_key,
        version=document.version,
        keys=document.nodes,
        revoked=document.revoked,
        verify=verify,
        mint=MINT,
    )


@dataclass(frozen=True, slots=True)
class PeerRequest:
    cluster_id: str
    sender_node: str
    audience_node: str
    body_digest: str
    signature: bytes

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _REQUEST_DOMAIN,
                "cluster": self.cluster_id,
                "sender": self.sender_node,
                "audience": self.audience_node,
                "body": self.body_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class AuthenticatedPeer:
    cluster_id: str
    node_id: str
    mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mint is not MINT:
            raise TypeError("AuthenticatedPeer is minted by authenticate_peer")


def authenticate_peer(
    trust: ClusterTrust, request: PeerRequest, *, audience_node: str, body: bytes
) -> AuthenticatedPeer:
    if request.cluster_id != trust.cluster_id:
        raise WrongClusterError("request belongs to another cluster")
    if request.audience_node != audience_node:
        raise PeerContractError("request is addressed to another node")
    if request.body_digest != body_digest(body):
        raise InvalidSignatureError("body does not match the signed digest")
    key = trust.require_active(request.sender_node)
    check_signature(trust.verify, key, request.signing_bytes(), request.signature)
    return AuthenticatedPeer(cluster_id=trust.cluster_id, node_id=request.sender_node, mint=MINT)
