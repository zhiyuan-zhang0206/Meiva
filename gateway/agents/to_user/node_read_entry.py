# meiva:link docs/history/2026-12-12/node-read-state-outbox.md

from asyncio import to_thread
from collections.abc import Callable
from uuid import UUID

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.agents.to_user.delivery.read_state import ReadStateOperationConflictError
from base.api_contracts.user_delivery import (
    PublicationReadCommand,
    PublicationReadQueued,
    PublicationReadResult,
)
from base.cluster.authority.peer_contract.placement import (
    BrokenPlacementChainError,
    PlacementConflictError,
    PlacementPrefix,
    StaleRedirectError,
)
from base.cluster.authority.peer_contract.trust import (
    InvalidSignatureError,
    RevokedNodeError,
    StaleMembershipError,
    UnknownNodeError,
    UserIngressNotAuthorizedError,
    WrongClusterError,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    UserOriginRequest,
    UserOriginScopeError,
)
from gateway.agents.to_user.node_read_commands import dispatch_publication_read_state
from gateway.agents.to_user.publications import (
    NodePublicationReadWriter,
    NodeReadStateRouteConflictError,
)
from gateway.agents.to_user.read_state_origin import sign_publication_read_state
from gateway.http.auth.request_principal import AuthPrincipal
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_outbox import (
    PublicationOutboxConflictError,
    QueuedPublicationReadState,
)


def node_publication_read_writer(
    *,
    writes: OwnerLocalWrites,
    signer: Callable[[bytes], bytes],
) -> NodePublicationReadWriter:
    local_node = writes.node.local_node

    def update(
        target: UUID,
        principal: AuthPrincipal,
        operation_key: str,
        command: PublicationReadCommand,
    ) -> PublicationReadResult | PublicationReadQueued:
        def sign(route: PlacementPrefix) -> tuple[UserOriginRequest, bytes]:
            if route.owner_node is None:
                raise BrokenPlacementChainError("verified placement lacks an owner")
            return sign_publication_read_state(
                target,
                principal,
                operation_key,
                command,
                trust=trust,
                ingress_node=local_node,
                audience_node=route.owner_node,
                routed_generation=route.generation,
                signer=signer,
            )

        def apply(proof: AuthorizedUserOrigin) -> PublicationReadResult | PublicationReadQueued:
            state = writes.apply_local_publication_read_state(proof, sign=signer)
            if isinstance(state, QueuedPublicationReadState):
                return PublicationReadQueued(operation_key=state.operation_key)
            revision = state.manual_unread_revision
            return PublicationReadResult(
                seen_id=state.seen_id,
                manual_unread_revision=None if revision is None else str(revision),
            )

        def enqueue(proof: AuthorizedUserOrigin) -> PublicationReadQueued:
            receipt = writes.enqueue_publication_read_state(proof)
            return PublicationReadQueued(operation_key=receipt.operation_key)

        try:
            trust, held, chain = writes.read_route_snapshot(target)
            return dispatch_publication_read_state(
                target,
                local_node=local_node,
                trust=trust,
                held=held,
                chain=chain,
                sign_command=sign,
                write_local=apply,
                enqueue_remote=enqueue,
            )
        except (
            AgentFrozenError,
            NotCurrentOwnerError,
            StaleMembershipError,
            StaleOwnerRouteError,
            StaleRedirectError,
            UnprovenFutureRouteError,
        ) as exc:
            raise NodeReadStateRouteConflictError(
                "Agent ownership changed. Retry this operation."
            ) from exc
        except (PublicationOutboxConflictError, ReadStateOperationConflictError) as exc:
            raise NodeReadStateRouteConflictError(
                "Operation key belongs to another read-state command."
            ) from exc
        except (
            BrokenPlacementChainError,
            InvalidSignatureError,
            PlacementConflictError,
            RevokedNodeError,
            UnknownNodeError,
            UserIngressNotAuthorizedError,
            UserOriginScopeError,
            WrongClusterError,
        ) as exc:
            raise PermissionError("User origin is not authorized.") from exc

    async def write(
        target: UUID,
        principal: AuthPrincipal,
        operation_key: str,
        command: PublicationReadCommand,
    ) -> PublicationReadResult | PublicationReadQueued:
        return await to_thread(update, target, principal, operation_key, command)

    return write
