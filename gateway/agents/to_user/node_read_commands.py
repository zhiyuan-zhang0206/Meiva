# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Callable, Sequence
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.placement import (
    BrokenPlacementChainError,
    PlacementLink,
    PlacementPrefix,
    StaleRedirectError,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    UserOriginRequest,
    UserOriginScopeError,
    verify_user_origin,
)


def verified_publication_route(
    target: UUID,
    *,
    local_node: str,
    trust: ClusterTrust,
    held: PlacementPrefix,
    chain: Sequence[PlacementLink],
) -> tuple[PlacementPrefix, str]:
    if parse_agent_uuid(target) != held.agent:
        raise BrokenPlacementChainError("placement prefix belongs to another agent")
    _ = trust.require_active(local_node)
    route = verify_placement_chain(trust, held=held, chain=chain)
    if route.generation < held.generation:
        raise StaleRedirectError("placement is older than the node's durable prefix")
    owner = route.owner_node
    if owner is None:
        raise BrokenPlacementChainError("placement does not identify an owner")
    _ = trust.require_active(owner)
    return route, owner


def authorize_publication_read_state(
    target: UUID,
    *,
    local_node: str,
    trust: ClusterTrust,
    held: PlacementPrefix,
    chain: Sequence[PlacementLink],
    sign_command: Callable[[PlacementPrefix], tuple[UserOriginRequest, bytes]],
) -> AuthorizedUserOrigin:
    route, owner = verified_publication_route(
        target, local_node=local_node, trust=trust, held=held, chain=chain
    )
    request, body = sign_command(route)
    if request.ingress_node != local_node or request.routed_generation != route.generation:
        raise UserOriginScopeError("user origin does not match the node and placement generation")
    return verify_user_origin(
        trust, request, local_node=owner, target_agent=target, action=request.action, body=body
    )


def dispatch_publication_read_state[Applied, Queued](
    target: UUID,
    *,
    local_node: str,
    trust: ClusterTrust,
    held: PlacementPrefix,
    chain: Sequence[PlacementLink],
    sign_command: Callable[[PlacementPrefix], tuple[UserOriginRequest, bytes]],
    write_local: Callable[[AuthorizedUserOrigin], Applied],
    enqueue_remote: Callable[[AuthorizedUserOrigin], Queued],
) -> Applied | Queued:
    proof = authorize_publication_read_state(
        target,
        local_node=local_node,
        trust=trust,
        held=held,
        chain=chain,
        sign_command=sign_command,
    )
    if proof.request.audience_node == local_node:
        return write_local(proof)
    return enqueue_remote(proof)
