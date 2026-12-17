# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from base.cluster.authority.peer_contract.placement import (
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError

__all__ = [
    "AuthorityState",
    "AuthorityStatus",
    "AuthorityUpdate",
    "activate_authority",
    "freeze_authority",
    "observe_supersession",
]


class AuthorityStatus(StrEnum):
    ACTIVE = "active"
    FROZEN = "frozen"
    RELINQUISHED = "relinquished"
    DIRECTORY_ONLY = "directory_only"


@dataclass(frozen=True, slots=True)
class AuthorityState:
    placement: PlacementPrefix
    status: AuthorityStatus | None = None
    local_node: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.status is not None:
            object.__setattr__(self, "status", AuthorityStatus(self.status))
        if bool(self.placement.digests) != (self.status is not None):
            raise PeerContractError("placement and authority status must be present together")

    @property
    def writable(self) -> bool:
        return (
            self.status is AuthorityStatus.ACTIVE
            and self.local_node is not None
            and self.placement.host_node == self.local_node
        )


@dataclass(frozen=True, slots=True)
class AuthorityUpdate:
    placement: PlacementPrefix
    status: AuthorityStatus


def activate_authority(
    trust: ClusterTrust,
    *,
    local_node: str,
    current: AuthorityState,
    chain: Sequence[PlacementLink],
) -> AuthorityUpdate | None:
    if current.status is AuthorityStatus.DIRECTORY_ONLY:
        raise PeerContractError("directory-only Agent authority cannot activate")
    offered = verify_placement_chain(trust, held=current.placement, chain=chain)
    if offered.host_node != local_node:
        raise PeerContractError("this node is not the head host of the placement")
    _ = trust.require_active(local_node)
    if offered.generation < current.placement.generation:
        raise PeerContractError("cannot activate a stale placement")
    if offered.generation == current.placement.generation:
        if current.status is AuthorityStatus.ACTIVE:
            return None
        if current.status is AuthorityStatus.FROZEN:
            raise PeerContractError("cannot activate a frozen generation")
    return AuthorityUpdate(offered, AuthorityStatus.ACTIVE)


def observe_supersession(
    trust: ClusterTrust, *, current: AuthorityState, chain: Sequence[PlacementLink]
) -> AuthorityUpdate | None:
    offered = verify_placement_chain(trust, held=current.placement, chain=chain)
    if current.status is AuthorityStatus.DIRECTORY_ONLY and offered != current.placement:
        raise PeerContractError("directory-only Agent authority cannot change placement")
    if offered.generation > current.placement.generation:
        return AuthorityUpdate(offered, AuthorityStatus.RELINQUISHED)
    return None


def freeze_authority(current: AuthorityState) -> AuthorityUpdate | None:
    if current.status is AuthorityStatus.DIRECTORY_ONLY:
        raise PeerContractError("directory-only Agent authority cannot transfer")
    if current.status in (None, AuthorityStatus.FROZEN):
        return None
    return AuthorityUpdate(current.placement, AuthorityStatus.FROZEN)
