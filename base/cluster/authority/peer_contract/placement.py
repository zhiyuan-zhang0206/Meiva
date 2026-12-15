# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, assert_never

from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    ClusterTrust,
    PeerContractError,
    WrongClusterError,
    canonical_json,
    check_signature,
)

__all__ = [
    "BrokenPlacementChainError",
    "LinkKind",
    "PlacementConflictError",
    "PlacementLink",
    "PlacementPrefix",
    "Reconciliation",
    "StaleRedirectError",
    "accept_redirect",
    "reconcile_placement",
    "verify_placement_chain",
]

_PLACEMENT_DOMAIN: Final = "meiva.placement.v1"


class BrokenPlacementChainError(PeerContractError): ...


class PlacementConflictError(PeerContractError): ...


class StaleRedirectError(PeerContractError): ...


class LinkKind(StrEnum):
    BIRTH = "BIRTH"
    ORIGIN = "ORIGIN"
    HANDOFF = "HANDOFF"
    RECOVERY = "RECOVERY"


@dataclass(frozen=True, slots=True)
class PlacementLink:
    cluster_id: str
    agent: uuid.UUID
    generation: int
    host_node: str
    kind: LinkKind
    previous_digest: str | None
    signer: str
    signature: bytes

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _PLACEMENT_DOMAIN,
                "cluster": self.cluster_id,
                "agent": str(self.agent),
                "generation": self.generation,
                # domain-owner-ok: v1 signed meiva.placement.v1 payloads on disk/wire commit to the "owner" key
                "owner": self.host_node,
                "kind": str(self.kind),
                "previous": self.previous_digest,
                "signer": self.signer,
            }
        )

    def digest(self) -> str:
        return hashlib.sha256(self.signing_bytes()).hexdigest()


@dataclass(frozen=True, slots=True)
class PlacementPrefix:
    cluster_id: str
    agent: uuid.UUID
    host_node: str | None = None
    digests: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if bool(self.digests) != (self.host_node is not None):
            raise BrokenPlacementChainError("placement host and digests must be present together")

    @property
    def generation(self) -> int:
        return len(self.digests) - 1


def _signer_key(trust: ClusterTrust, link: PlacementLink, previous: PlacementLink | None) -> bytes:
    kind = LinkKind(link.kind)
    match kind:
        case LinkKind.ORIGIN | LinkKind.RECOVERY:
            if link.signer != OPERATOR:
                raise BrokenPlacementChainError(f"{link.kind} must be signed by the operator")
            return trust.operator_key
        case LinkKind.BIRTH:
            if link.signer != link.host_node:
                raise BrokenPlacementChainError("a birth is attested by the hosting runner")
            return trust.require_active(link.signer)
        case LinkKind.HANDOFF:
            if previous is None or link.signer != previous.host_node:
                raise BrokenPlacementChainError("a handoff is granted by the previous host")
            return trust.require_active(link.signer)
    assert_never(kind)


def _check_position(link: PlacementLink, previous_digest: str | None, index: int) -> None:
    if type(link.generation) is not int or link.generation != index:
        raise BrokenPlacementChainError(
            f"link at index {index} claims generation {link.generation}"
        )
    starts_chain = link.kind in {LinkKind.BIRTH, LinkKind.ORIGIN}
    if (previous_digest is None) != starts_chain:
        raise BrokenPlacementChainError(f"{link.kind} is out of place at index {index}")
    if link.previous_digest != previous_digest:
        raise BrokenPlacementChainError("link does not extend the previous link")


def verify_placement_chain(
    trust: ClusterTrust, *, held: PlacementPrefix, chain: Sequence[PlacementLink]
) -> PlacementPrefix:
    if trust.cluster_id != held.cluster_id:
        raise WrongClusterError("placement prefix belongs to another cluster")
    if not chain:
        raise BrokenPlacementChainError("empty placement chain")
    previous: PlacementLink | None = None
    digests: list[str] = []
    for index, link in enumerate(chain):
        if link.cluster_id != held.cluster_id:
            raise WrongClusterError("placement link belongs to another cluster")
        if link.agent != held.agent:
            raise BrokenPlacementChainError("placement link belongs to another agent")
        _check_position(link, digests[-1] if digests else None, index)
        digest = link.digest()
        if index >= len(held.digests) or digest != held.digests[index]:
            _verify_new_link(trust, link, previous)
        digests.append(digest)
        previous = link
    head = chain[-1]
    offered = PlacementPrefix(held.cluster_id, held.agent, head.host_node, tuple(digests))
    relation = reconcile_placement(held, offered)
    if relation is Reconciliation.CONFLICT:
        raise PlacementConflictError("placement forks the durable prefix")
    if relation is Reconciliation.NEWER:
        _ = trust.require_active(head.host_node)
    return offered


def _verify_new_link(
    trust: ClusterTrust, link: PlacementLink, previous: PlacementLink | None
) -> None:
    _ = trust.key_of(link.host_node)
    check_signature(
        trust.verify, _signer_key(trust, link, previous), link.signing_bytes(), link.signature
    )


class Reconciliation(StrEnum):
    SAME = "SAME"
    NEWER = "NEWER"
    STALE = "STALE"
    CONFLICT = "CONFLICT"


def reconcile_placement(known: PlacementPrefix, offered: PlacementPrefix) -> Reconciliation:
    if known.cluster_id != offered.cluster_id:
        raise WrongClusterError("placements belong to different clusters")
    if known.agent != offered.agent:
        raise BrokenPlacementChainError("placements describe different agents")
    common = min(len(known.digests), len(offered.digests))
    if known.digests[:common] != offered.digests[:common]:
        return Reconciliation.CONFLICT
    if len(offered.digests) > len(known.digests):
        return Reconciliation.NEWER
    if len(offered.digests) < len(known.digests):
        return Reconciliation.STALE
    return Reconciliation.SAME


def accept_redirect(
    trust: ClusterTrust,
    *,
    held: PlacementPrefix,
    routed_generation: int,
    chain: Sequence[PlacementLink],
) -> PlacementPrefix:
    offered = verify_placement_chain(trust, held=held, chain=chain)
    if offered.generation < held.generation or offered.generation <= routed_generation:
        raise StaleRedirectError("redirect does not advance the route within the durable chain")
    if offered.generation == held.generation:
        _ = trust.require_active(chain[-1].host_node)
    return offered
