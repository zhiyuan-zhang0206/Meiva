from asyncio import to_thread
from collections.abc import Callable
from dataclasses import dataclass, replace
from uuid import UUID

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.agents.incarnation.identity import InvalidAgentIdentityError, parse_agent_uuid
from base.api_contracts.user_delivery import UserDeliveryMode, UserMessage
from base.cluster.authority.peer_contract.placement import StaleRedirectError
from base.cluster.authority.peer_contract.publication_feed import (
    PublicationFeedGrant,
    PublicationFeedQuery,
    PublicationFeedRequest,
)
from base.cluster.authority.peer_contract.trust import (
    PeerContractError,
    StaleMembershipError,
    body_digest,
)
from gateway.agents.to_user.node_read_commands import verified_publication_route
from gateway.agents.to_user.publications import (
    NodePublicationFeedReader,
    NodeReadStateRouteConflictError,
    UserMessageFeed,
)
from gateway.http.auth.request_principal import AuthPrincipal
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites


@dataclass(frozen=True)
class AuthorizedFeedDisplay:
    display_id: int
    mode: UserDeliveryMode


def node_publication_feed_reader(
    *,
    writes: OwnerLocalWrites,
    authorize_target: Callable[[UUID, AuthPrincipal], AuthorizedFeedDisplay],
    grant: PublicationFeedGrant,
    signer: Callable[[bytes], bytes],
) -> NodePublicationFeedReader:
    local_node = writes.node.local_node

    def read(ref: str, principal: AuthPrincipal, query: PublicationFeedQuery) -> UserMessageFeed:
        try:
            target = parse_agent_uuid(ref)
        except InvalidAgentIdentityError as exc:
            raise LookupError("Publication feed requires an agent UUID") from exc
        display = authorize_target(target, principal)
        try:
            trust, held, chain = writes.read_route_snapshot(target)
            route, owner = verified_publication_route(
                target, local_node=local_node, trust=trust, held=held, chain=chain
            )
            if owner != local_node:
                raise ConnectionError("Publication feed requires a local owner")
            body = query.canonical_bytes()
            request = PublicationFeedRequest(
                grant=grant,
                audience_node=owner,
                principal_kind=principal.kind,
                principal_subject=principal.subject,
                target_agent=target,
                routed_generation=route.generation,
                query_digest=body_digest(body),
                signature=b"",
            )
            request = replace(request, signature=signer(request.signing_bytes()))
            page = writes.read_publication_page(
                target, request, body, authenticated_ingress_node=local_node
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
                "Agent ownership or membership changed. Retry this read."
            ) from exc
        except PeerContractError as exc:
            raise PermissionError("Publication feed origin is not authorized.") from exc

        return UserMessageFeed(
            mode=display.mode,
            seen_id=page.seen_id,
            items=[
                UserMessage(
                    id=row.id,
                    agent_id=display.display_id,
                    mode=UserDeliveryMode(row.mode),
                    source_key=row.source_key,
                    content=row.content,
                    suggestions=list(row.suggestions),
                    created_at=row.created_at,
                    seen=row.id <= page.seen_id,
                    body_state=(
                        "temporarily_unavailable"
                        if row.content is None and row.runtime_source_key is not None
                        else None
                    ),
                )
                for row in page.items
            ],
        )

    async def read_async(
        target: str, principal: AuthPrincipal, query: PublicationFeedQuery
    ) -> UserMessageFeed:
        return await to_thread(read, target, principal, query)

    return read_async
