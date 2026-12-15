from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel

from base.api_contracts.status import (
    LiveOwnerStatus,
    LiveOwnerUsage,
    LiveSubscriptionBalances,
    OwnerUsageRequest,
)

type ReadState = Literal["responding", "degraded", "unavailable", "unverified"]
type ServiceName = Literal["entry_gateway", "local_agent_owner", "agent_owner_peer"]

_NO_CACHE = {"Cache-Control": "no-store"}


class _Service(BaseModel):
    service: ServiceName
    state: ReadState
    observed_at: AwareDatetime | None


class _Node(BaseModel):
    node: str
    state: ReadState
    observed_at: AwareDatetime | None
    services: tuple[_Service, ...]
    agent_count: None = None
    up_since_at: None = None


class NodeStatusSnapshot(BaseModel):
    scope: Literal["live_node_owners"] = "live_node_owners"
    observed_at: AwareDatetime
    nodes: tuple[_Node, ...]
    full_cluster_status: Literal["unavailable"] = "unavailable"


def live_node_status_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_owner: Callable[[str, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(prefix="/api/node/status", dependencies=[Depends(authenticate)])

    @router.get("/live")
    async def status(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Live Node Status takes no parameters", headers=_NO_CACHE)
        reply = await call_owner("status", {})
        if reply.status_code != 200:
            raise HTTPException(503, "Local agent host is unavailable", headers=_NO_CACHE)
        try:
            result = _live_snapshot(LiveOwnerStatus.model_validate_json(bytes(reply.body)))
        except ValueError:
            raise HTTPException(
                503, "Local agent host status is unavailable", headers=_NO_CACHE
            ) from None
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    @router.get("/usage")
    async def usage(request: Request) -> Response:
        pairs = request.query_params.multi_items()
        if len(pairs) != 1 or pairs[0][0] != "hours":
            raise HTTPException(400, "An Agent Host usage window is required", headers=_NO_CACHE)
        raw = pairs[0][1]
        if raw not in {"0", "1", "6", "24", "72", "168", "720"}:
            raise HTTPException(400, "Invalid Agent Host usage window", headers=_NO_CACHE)
        query = OwnerUsageRequest.model_validate({"hours": int(raw)})
        reply = await call_owner("usage", {"hours": query.hours})
        if reply.status_code != 200:
            raise HTTPException(503, "Local Agent Host usage is unavailable", headers=_NO_CACHE)
        try:
            result = LiveOwnerUsage.model_validate_json(bytes(reply.body))
        except ValueError:
            raise HTTPException(
                503, "Local Agent Host usage is unavailable", headers=_NO_CACHE
            ) from None
        if result.window_hours != query.hours:
            raise HTTPException(
                503, "Local Agent Host usage window does not match", headers=_NO_CACHE
            )
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    @router.get("/balances")
    async def balances(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Subscription balances take no parameters", headers=_NO_CACHE)
        reply = await call_owner("balances", {})
        if reply.status_code != 200:
            raise HTTPException(503, "Subscription balances are unavailable", headers=_NO_CACHE)
        try:
            result = LiveSubscriptionBalances.model_validate_json(bytes(reply.body))
        except ValueError:
            raise HTTPException(
                503, "Subscription balances are unavailable", headers=_NO_CACHE
            ) from None
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    return router


def _live_snapshot(owner: LiveOwnerStatus) -> NodeStatusSnapshot:
    seen = owner.observed_at
    local = _Node(
        node=owner.node,
        state="responding",
        observed_at=seen,
        services=(
            _Service(service="entry_gateway", state="responding", observed_at=seen),
            _Service(service="local_agent_owner", state="responding", observed_at=seen),
        ),
    )
    peers: list[_Node] = []
    for peer in owner.peers:
        seen_at = None if peer.state == "unverified" else seen
        observed = _Service(service="agent_owner_peer", state=peer.state, observed_at=seen_at)
        peers.append(
            _Node(node=peer.node, state=peer.state, observed_at=seen_at, services=(observed,))
        )
    return NodeStatusSnapshot(scope="live_node_owners", observed_at=seen, nodes=(local, *peers))
