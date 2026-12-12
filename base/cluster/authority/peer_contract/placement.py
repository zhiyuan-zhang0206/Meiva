# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from base.cluster.authority.peer_contract.trust import (
    MINT,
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
    "Reconciliation",
    "StaleRedirectError",
    "VerifiedPlacement",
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
    owner_node: str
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
                "owner": self.owner_node,
                "kind": str(self.kind),
                "previous": self.previous_digest,
                "signer": self.signer,
            }
        )

    def digest(self) -> str:
        return hashlib.sha256(self.signing_bytes()).hexdigest()


@dataclass(frozen=True, slots=True)
class VerifiedPlacement:
    cluster_id: str
    agent: uuid.UUID
    owner_node: str
    digests: tuple[str, ...]
    mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mint is not MINT:
            raise TypeError("VerifiedPlacement is minted by verify_placement_chain")

    @property
    def generation(self) -> int:
        return len(self.digests) - 1

    @property
    def head_digest(self) -> str:
        return self.digests[-1]


def _signer_key(trust: ClusterTrust, link: PlacementLink, previous: PlacementLink | None) -> bytes:
    match link.kind:
        case LinkKind.ORIGIN | LinkKind.RECOVERY:
            if link.signer != OPERATOR:
                raise BrokenPlacementChainError(f"{link.kind} must be signed by the operator")
            return trust.operator_key
        case LinkKind.BIRTH:
            if link.signer != link.owner_node:
                raise BrokenPlacementChainError("a birth is attested by the owning runner")
            return trust.key_of(link.signer)
        case LinkKind.HANDOFF:
            if previous is None or link.signer != previous.owner_node:
                raise BrokenPlacementChainError("a handoff is granted by the previous owner")
            return trust.key_of(link.signer)


def _check_position(link: PlacementLink, previous: PlacementLink | None, index: int) -> None:
    if link.generation != index:
        raise BrokenPlacementChainError(
            f"link at index {index} claims generation {link.generation}"
        )
    starts_chain = link.kind in {LinkKind.BIRTH, LinkKind.ORIGIN}
    if (previous is None) != starts_chain:
        raise BrokenPlacementChainError(f"{link.kind} is out of place at index {index}")
    expected = None if previous is None else previous.digest()
    if link.previous_digest != expected:
        raise BrokenPlacementChainError("link does not extend the previous link")


def verify_placement_chain(
    trust: ClusterTrust, agent: uuid.UUID, chain: Sequence[PlacementLink]
) -> VerifiedPlacement:
    if not chain:
        raise BrokenPlacementChainError("empty placement chain")
    previous: PlacementLink | None = None
    for index, link in enumerate(chain):
        if link.cluster_id != trust.cluster_id:
            raise WrongClusterError("placement link belongs to another cluster")
        if link.agent != agent:
            raise BrokenPlacementChainError("placement link belongs to another agent")
        _check_position(link, previous, index)
        _ = trust.key_of(link.owner_node)
        check_signature(
            trust.verify, _signer_key(trust, link, previous), link.signing_bytes(), link.signature
        )
        previous = link
    head = chain[-1]
    _ = trust.require_active(head.owner_node)
    return VerifiedPlacement(
        cluster_id=trust.cluster_id,
        agent=agent,
        owner_node=head.owner_node,
        digests=tuple(link.digest() for link in chain),
        mint=MINT,
    )


class Reconciliation(StrEnum):
    SAME = "SAME"
    NEWER = "NEWER"
    STALE = "STALE"
    CONFLICT = "CONFLICT"


def reconcile_placement(known: VerifiedPlacement, offered: VerifiedPlacement) -> Reconciliation:
    if (known.cluster_id, known.agent) != (offered.cluster_id, offered.agent):
        raise PeerContractError("placements describe different agents")
    common = min(len(known.digests), len(offered.digests))
    if known.digests[:common] != offered.digests[:common]:
        return Reconciliation.CONFLICT
    if len(offered.digests) > len(known.digests):
        return Reconciliation.NEWER
    if len(offered.digests) < len(known.digests):
        return Reconciliation.STALE
    return Reconciliation.SAME


def accept_redirect(
    trust: ClusterTrust, agent: uuid.UUID, routed_generation: int, chain: Sequence[PlacementLink]
) -> VerifiedPlacement:
    verified = verify_placement_chain(trust, agent, chain)
    if verified.generation <= routed_generation:
        raise StaleRedirectError(
            f"redirect reaches generation {verified.generation}; the route already targets {routed_generation}"
        )
    return verified
