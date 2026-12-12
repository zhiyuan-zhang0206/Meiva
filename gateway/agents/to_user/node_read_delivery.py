# meiva:link docs/history/2026-12-12/node-read-state-outbox.md

from asyncio import to_thread
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import TypeAdapter

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.api_contracts.user_delivery import PublicationReadCommand
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.publication_read_ack import PublicationReadAck
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    UserOriginRequest,
    UserOriginScopeError,
)
from base.cluster.authority.peer_contract.wire import decode_user_origin_request
from gateway.agents.to_user.node_read_commands import authorize_publication_read_state
from gateway.agents.to_user.read_state_origin import sign_publication_read_state
from gateway.http.auth.request_principal import AuthPrincipal
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_outbox import PendingPublicationReadState

_COMMAND: TypeAdapter[PublicationReadCommand] = TypeAdapter(PublicationReadCommand)


@dataclass(frozen=True, slots=True)
class ReadStateDeliveryPage:
    after_id: int
    scanned: int
    settled: int


@dataclass(frozen=True, slots=True)
class PublicationReadPeerReply:
    ack: PublicationReadAck
    result: bytes


def _authorize_pending(
    writes: OwnerLocalWrites,
    item: PendingPublicationReadState,
    signer: Callable[[bytes], bytes],
) -> AuthorizedUserOrigin:
    principal = AuthPrincipal("cluster", "administrator")
    if item.principal != f"{principal.kind}:{principal.subject}":
        raise UserOriginScopeError("unsupported persisted read-state principal")
    target = item.receipt.target_agent
    trust, held, chain = writes.read_route_snapshot(target)
    command = _COMMAND.validate_json(item.body)
    if command.action != item.action:
        raise UserOriginScopeError("persisted read-state action differs from its body")
    local_node = writes.node.local_node

    def sign(route: PlacementPrefix) -> tuple[UserOriginRequest, bytes]:
        owner = route.owner_node
        if owner is None:
            raise UserOriginScopeError("read-state placement has no owner")
        request, body = sign_publication_read_state(
            target,
            principal,
            item.receipt.operation_key,
            command,
            trust=trust,
            ingress_node=local_node,
            audience_node=owner,
            routed_generation=route.generation,
            signer=signer,
        )
        if body != item.body:
            raise UserOriginScopeError("persisted read-state body is not canonical")
        return request, body

    return authorize_publication_read_state(
        target, local_node=local_node, trust=trust, held=held, chain=chain, sign_command=sign
    )


async def deliver_publication_read_page(
    writes: OwnerLocalWrites,
    *,
    signer: Callable[[bytes], bytes],
    exchange: Callable[[UserOriginRequest, bytes], Awaitable[PublicationReadPeerReply]],
    after_id: int,
    limit: int,
) -> ReadStateDeliveryPage:
    pending = await to_thread(writes.pending_publication_read_state, after_id=after_id, limit=limit)
    settled = 0
    for item in pending:
        after_id = item.receipt.queue_id
        try:
            proof = await to_thread(_authorize_pending, writes, item, signer)
            attempt = await to_thread(
                writes.record_publication_read_attempt, item.receipt.queue_id, proof
            )
            reply = await exchange(proof.request, proof.body)
            settled += int(
                await to_thread(
                    writes.settle_publication_read_attempt, attempt, reply.ack, reply.result
                )
            )
        except (
            ConnectionError,
            TimeoutError,
            PeerContractError,
            AgentFrozenError,
            NotCurrentOwnerError,
            StaleOwnerRouteError,
            UnprovenFutureRouteError,
        ):
            continue
    return ReadStateDeliveryPage(after_id, len(pending), settled)


async def accept_publication_read_delivery(
    writes: OwnerLocalWrites,
    *,
    request_payload: bytes,
    signature: bytes,
    body: bytes,
    signer: Callable[[bytes], bytes],
) -> PublicationReadPeerReply:
    request = decode_user_origin_request(request_payload, signature)
    ack, result = await to_thread(
        writes.commit_publication_read_delivery,
        request.target_agent,
        request,
        body,
        action=request.action,
        sign=signer,
    )
    return PublicationReadPeerReply(ack, result)
