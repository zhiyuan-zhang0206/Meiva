# meiva:link base/cluster/docs/peer-contract.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import InitVar, dataclass, field
from enum import StrEnum
from typing import Final

from base.cluster.authority.peer_contract.placement import (
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import (
    AuthenticatedPeer,
    ClusterTrust,
    PeerContractError,
    PeerRequest,
    StaleMembershipError,
    WrongClusterError,
    authenticate_peer,
)

__all__ = [
    "AuthorityState",
    "AuthorityStatus",
    "AuthorityUpdate",
    "AuthorizedOrigin",
    "StaleOriginError",
    "UnprovenOriginError",
    "activate_authority",
    "authorize_agent_origin",
    "authorize_agent_request",
    "freeze_authority",
    "observe_supersession",
]

_VERIFIED: Final = object()


class StaleOriginError(PeerContractError): ...


class UnprovenOriginError(PeerContractError): ...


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
            and self.placement.owner_node == self.local_node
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
    if offered.owner_node != local_node:
        raise PeerContractError("this node is not the head owner of the placement")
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


@dataclass(frozen=True, slots=True)
class AuthorizedOrigin:
    peer: AuthenticatedPeer
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError("AuthorizedOrigin must come from authorize_agent_origin")

    @property
    def principal(self) -> str:
        return f"agent:{self.peer.agent}"


def authorize_agent_origin(
    trust: ClusterTrust,
    peer: AuthenticatedPeer,
    *,
    local_node: str,
    held: PlacementPrefix | AuthorityState,
) -> AuthorizedOrigin:
    if isinstance(held, AuthorityState):
        if held.status is AuthorityStatus.DIRECTORY_ONLY:
            raise PeerContractError("directory-only Agent cannot send")
        held = held.placement
    if not (peer.cluster_id == held.cluster_id == trust.cluster_id):
        raise WrongClusterError("peer and placement belong to different clusters")
    if peer.membership != trust.revision:
        raise StaleMembershipError("peer was verified against a different membership revision")
    if peer.audience_node != local_node or peer.agent != held.agent:
        raise PeerContractError(
            "signed origin is addressed to another node or describes another agent"
        )
    if peer.generation < held.generation:
        raise StaleOriginError(
            f"sender at generation {peer.generation}; latest verified is {held.generation}"
        )
    if peer.generation > held.generation:
        raise UnprovenOriginError(
            f"sender claims generation {peer.generation}; verified only {held.generation}"
        )
    if peer.node_id != held.owner_node:
        raise PeerContractError("an agent origin must arrive from its owner node")
    return AuthorizedOrigin(peer, _verified=_VERIFIED)


def authorize_agent_request(
    trust: ClusterTrust,
    request: PeerRequest,
    *,
    local_node: str,
    action: str,
    body: bytes,
    held: PlacementPrefix,
) -> AuthorizedOrigin:
    peer = authenticate_peer(trust, request, audience_node=local_node, action=action, body=body)
    return authorize_agent_origin(trust, peer, local_node=local_node, held=held)
