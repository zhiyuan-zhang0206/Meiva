# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from enum import StrEnum

from base.cluster.authority.peer_contract.placement import (
    PlacementConflictError,
    Reconciliation,
    VerifiedPlacement,
)
from base.cluster.authority.peer_contract.trust import (
    MINT,
    AuthenticatedPeer,
    PeerContractError,
    WrongClusterError,
)

__all__ = [
    "ActivatedAuthority",
    "AuthorityStatus",
    "AuthorizedOrigin",
    "StaleOriginError",
    "UnprovenOriginError",
    "activate_authority",
    "authorize_agent_origin",
    "freeze_authority",
    "observe_supersession",
]


class StaleOriginError(PeerContractError): ...


class UnprovenOriginError(PeerContractError): ...


class AuthorityStatus(StrEnum):
    ACTIVE = "ACTIVE"
    FROZEN = "FROZEN"
    RELINQUISHED = "RELINQUISHED"


@dataclass(frozen=True, slots=True)
class ActivatedAuthority:
    agent: uuid.UUID
    cluster_id: str
    generation: int
    owner_node: str
    head_digest: str
    status: AuthorityStatus

    @property
    def writable(self) -> bool:
        return self.status is AuthorityStatus.ACTIVE


def _authority_of(verified: VerifiedPlacement, status: AuthorityStatus) -> ActivatedAuthority:
    return ActivatedAuthority(
        agent=verified.agent,
        cluster_id=verified.cluster_id,
        generation=verified.generation,
        owner_node=verified.owner_node,
        head_digest=verified.head_digest,
        status=status,
    )


def _compare(current: ActivatedAuthority, verified: VerifiedPlacement) -> Reconciliation:
    if (current.cluster_id, current.agent) != (verified.cluster_id, verified.agent):
        raise PeerContractError("placement describes a different agent")
    if verified.generation < current.generation:
        return Reconciliation.STALE
    if verified.generation > current.generation:
        return Reconciliation.NEWER
    return (
        Reconciliation.SAME
        if verified.head_digest == current.head_digest
        else Reconciliation.CONFLICT
    )


def activate_authority(
    *, local_node: str, current: ActivatedAuthority | None, verified: VerifiedPlacement
) -> ActivatedAuthority:
    if verified.owner_node != local_node:
        raise PeerContractError("this node is not the head owner of the placement")
    if current is None:
        return _authority_of(verified, AuthorityStatus.ACTIVE)
    match _compare(current, verified):
        case Reconciliation.NEWER:
            return _authority_of(verified, AuthorityStatus.ACTIVE)
        case Reconciliation.SAME if current.status is AuthorityStatus.ACTIVE:
            return current
        case Reconciliation.CONFLICT:
            raise PlacementConflictError("a second owner claim at the active generation")
        case _:
            raise PeerContractError(
                f"cannot activate over a {current.status} authority at this generation"
            )


def observe_supersession(
    *, local_node: str, current: ActivatedAuthority, verified: VerifiedPlacement
) -> ActivatedAuthority:
    match _compare(current, verified):
        case Reconciliation.CONFLICT:
            raise PlacementConflictError("a second owner claim at the active generation")
        case Reconciliation.NEWER if verified.owner_node != local_node:
            return _authority_of(verified, AuthorityStatus.RELINQUISHED)
        case _:
            return current


def freeze_authority(current: ActivatedAuthority) -> ActivatedAuthority:
    if current.status is AuthorityStatus.ACTIVE:
        return replace(current, status=AuthorityStatus.FROZEN)
    return current


@dataclass(frozen=True, slots=True)
class AuthorizedOrigin:
    principal: str
    agent: uuid.UUID
    generation: int
    mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mint is not MINT:
            raise TypeError("AuthorizedOrigin is minted by authorize_agent_origin")


def authorize_agent_origin(
    peer: AuthenticatedPeer, *, claimed_generation: int, known: VerifiedPlacement
) -> AuthorizedOrigin:
    if peer.cluster_id != known.cluster_id:
        raise WrongClusterError("peer and placement belong to different clusters")
    if claimed_generation < known.generation:
        raise StaleOriginError(
            f"sender at generation {claimed_generation}; latest verified is {known.generation}"
        )
    if claimed_generation > known.generation:
        raise UnprovenOriginError(
            f"sender claims generation {claimed_generation}; verified only {known.generation}"
        )
    if peer.node_id != known.owner_node:
        raise PeerContractError("an agent origin must arrive from its owner node")
    return AuthorizedOrigin(
        principal=f"agent:{known.agent}", agent=known.agent, generation=known.generation, mint=MINT
    )
