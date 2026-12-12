import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import UUID7, BaseModel

from base.agents.to_user.delivery.read_state import ReadStateOperationConflictError
from base.agents.to_user.delivery.reference import StoredPublication, read_publication_feed
from base.agents.to_user.delivery.store import (
    DeliveryConflictError,
    advance_seen,
    delivery_mode,
    publish,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.user_delivery import (
    MarkSeen,
    PublicationReadCommand,
    PublicationReadQueued,
    PublicationReadResult,
    PublishMessage,
    SeenResult,
    UserDeliveryMode,
    UserMessage,
)
from base.cluster.authority.peer_contract.publication_feed import PublicationFeedQuery
from base.db.transaction import write_transaction
from base.events.live.announce import publish_agent_updated
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.keyed_operations import existing_receipt, operation_key, save_receipt
from gateway.agents.to_user.publication_body import publication_bodies
from gateway.http.auth.request_principal import (
    AuthPrincipal,
    PrincipalScopeError,
    has_human_credential,
    keyed_principal,
)
from gateway.http.config import (
    GatewayAppState,
    gateway_clock,
    gateway_config,
    gateway_state,
    state_as,
)

router = APIRouter()
pg_publication_feed_router = APIRouter()
pg_read_state_router = APIRouter()
node_read_state_router = APIRouter()


class UserMessageFeed(BaseModel):
    mode: UserDeliveryMode
    seen_id: int
    items: list[UserMessage]


@pg_publication_feed_router.get(
    "/api/agents/{agent_id}/user-messages", dependencies=[Depends(deny_isolated_result_read)]
)
async def get_messages(
    agent_id: int,
    request: Request,
    *,
    pending: bool = False,
    after_id: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    newest: bool = False,
) -> UserMessageFeed:
    def read() -> tuple[UserDeliveryMode, int, list[StoredPublication]]:
        with gateway_state(request).db_pool.connection() as conn:
            return read_publication_feed(
                conn,
                agent_id,
                default_mode=gateway_config(request).user_delivery_mode,
                pending=pending,
                after_id=after_id,
                limit=limit,
                newest=newest,
            )

    try:
        mode, seen, rows = await asyncio.to_thread(read)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    items = await publication_bodies(request, rows)
    return UserMessageFeed(mode=mode, seen_id=seen, items=items)


type NodePublicationFeedReader = Callable[
    [str, AuthPrincipal, PublicationFeedQuery], Awaitable[UserMessageFeed]
]


def node_publication_feed_router(read_feed: NodePublicationFeedReader | None) -> APIRouter:
    node_router = APIRouter()

    @node_router.get("/api/agents/{agent_id}/user-messages")
    async def get_node_messages(
        agent_id: str,
        request: Request,
        *,
        pending: bool = False,
        after_id: Annotated[int, Query(ge=0, le=MAX_SEQ)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
        newest: bool = False,
    ) -> UserMessageFeed:
        principal = getattr(request.state, "auth_principal", None)
        if not isinstance(principal, AuthPrincipal):
            raise HTTPException(401, "Publication feed requires an authenticated principal")
        if not has_human_credential(request):
            raise HTTPException(403, "Permission denied for publication feed")
        if read_feed is None:
            raise HTTPException(503, "Publication feed owner is unavailable")
        query = PublicationFeedQuery(pending=pending, after_id=after_id, limit=limit, newest=newest)
        try:
            return await read_feed(agent_id, principal, query)
        except PermissionError as exc:
            raise HTTPException(403, "Permission denied for publication feed") from exc
        except LookupError as exc:
            raise HTTPException(404, "Agent not found") from exc
        except NodeReadStateRouteConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ConnectionError as exc:
            raise HTTPException(503, "Publication feed owner is unavailable") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    return node_router


@router.post("/api/agents/{agent_id}/user-messages", status_code=201)
async def post_message(
    agent_id: int,
    body: PublishMessage,
    request: Request,
    key: Annotated[str, Depends(operation_key)],
) -> UserMessage:
    now = gateway_clock(request).now()

    def write() -> UserMessage:
        with write_transaction(gateway_state(request).db_pool) as conn:
            mode = delivery_mode(conn, agent_id, gateway_config(request).user_delivery_mode)
            if mode is not UserDeliveryMode.SDK:
                raise HTTPException(409, "meiva.ui.publish requires user_delivery_mode=sdk")
            return publish(conn, agent_id, f"sdk:{key}", body, mode=mode, created_at=now)

    try:
        result = await asyncio.to_thread(write)
    except DeliveryConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    await publish_agent_updated(gateway_state(request).bus, agent_id)
    return result


@pg_read_state_router.post("/api/keyed/v1/agents/{agent_id}/user-messages/seen")
async def mark_seen(
    agent_id: int,
    body: MarkSeen,
    request: Request,
    key: Annotated[str, Depends(operation_key)],
) -> SeenResult:
    payload = body.model_dump(mode="json")

    def write() -> SeenResult:
        with write_transaction(gateway_state(request).db_pool) as conn:
            previous = existing_receipt(conn, request.url.path, key, payload)
            if previous is not None:
                return SeenResult.model_validate(previous)
            cursor, advanced = advance_seen(conn, agent_id, body.up_to_id)
            result = SeenResult(seen_id=cursor, advanced=advanced)
            save_receipt(conn, request.url.path, key, payload, result.model_dump(mode="json"))
            return result

    try:
        result = await asyncio.to_thread(write)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if result.advanced:
        await publish_agent_updated(gateway_state(request).bus, agent_id)
    return result


class NodeReadStateRouteConflictError(RuntimeError): ...


type NodePublicationReadWriter = Callable[
    [UUID, AuthPrincipal, str, PublicationReadCommand],
    Awaitable[PublicationReadResult | PublicationReadQueued],
]


class NodePublicationReadAppState(GatewayAppState):
    publication_read_writer: NodePublicationReadWriter | None


@node_read_state_router.post(
    "/api/keyed/v1/agents/{agent_id}/user-messages/read-state",
    response_model=PublicationReadResult,
    responses={202: {"model": PublicationReadQueued}},
)
async def write(
    agent_id: UUID7,
    body: PublicationReadCommand,
    request: Request,
    operation: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> PublicationReadResult | JSONResponse:
    try:
        principal = keyed_principal(request, operation)
    except PrincipalScopeError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not has_human_credential(request):
        raise HTTPException(403, "Permission denied for publication read state")
    write_read_state = state_as(request, NodePublicationReadAppState).publication_read_writer
    if write_read_state is None:
        raise HTTPException(503, "Publication read-state owner is unavailable")
    try:
        result = await write_read_state(agent_id, principal, operation, body)
    except PermissionError as exc:
        raise HTTPException(403, "Permission denied for publication read state") from exc
    except LookupError as exc:
        raise HTTPException(404, "Agent not found") from exc
    except (NodeReadStateRouteConflictError, ReadStateOperationConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    if isinstance(result, PublicationReadQueued):
        return JSONResponse(status_code=202, content=result.model_dump(mode="json"))
    return result
