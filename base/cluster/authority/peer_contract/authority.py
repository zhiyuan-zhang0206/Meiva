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


# meiva:note
# One agent's authority as a host reads it. `host_node` is the agent's host: the host reads it from
# `host_agent_registry.host_node`, and the placement store fills it with the head of the signed
# chain it holds. A host writes an agent only when it is that host and the agent is `active`; an
# agent with no placement chain is a valid local agent the host gives an `active` status from its
# registry. The chain (`placement`) is legacy evidence kept until the contract release.
@dataclass(frozen=True, slots=True)
class AuthorityState:
    placement: PlacementPrefix
    status: AuthorityStatus | None = None
    local_node: str | None = field(default=None, kw_only=True)
    host_node: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.status is not None:
            object.__setattr__(self, "status", AuthorityStatus(self.status))

    @property
    def writable(self) -> bool:
        return (
            self.status is AuthorityStatus.ACTIVE
            and self.local_node is not None
            and self.host_node == self.local_node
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
    offered = verify_placement_chain(trust, held=current.placement, chain=chain)
    if offered.host_node != local_node:
        raise PeerContractError("this node is not the head host of the placement")
    _ = trust.require_active(local_node)
    if len(offered.digests) < len(current.placement.digests):
        raise PeerContractError("cannot activate a stale placement")
    if len(offered.digests) == len(current.placement.digests):
        if current.status is AuthorityStatus.ACTIVE:
            return None
        if current.status is AuthorityStatus.FROZEN:
            raise PeerContractError("cannot activate a frozen generation")
    return AuthorityUpdate(offered, AuthorityStatus.ACTIVE)


def observe_supersession(
    trust: ClusterTrust, *, current: AuthorityState, chain: Sequence[PlacementLink]
) -> AuthorityUpdate | None:
    offered = verify_placement_chain(trust, held=current.placement, chain=chain)
    if len(offered.digests) > len(current.placement.digests):
        return AuthorityUpdate(offered, AuthorityStatus.RELINQUISHED)
    return None


def freeze_authority(current: AuthorityState) -> AuthorityUpdate | None:
    if current.status in (None, AuthorityStatus.FROZEN):
        return None
    return AuthorityUpdate(current.placement, AuthorityStatus.FROZEN)
