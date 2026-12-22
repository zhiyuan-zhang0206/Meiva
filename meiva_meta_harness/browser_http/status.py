from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from base.api_contracts.host.status import (
    HOST_USAGE_WINDOWS,
    HostUsageRequest,
    LiveHostStatus,
    LiveHostUsage,
    LiveSubscriptionBalances,
    NodeStatusObservation,
    NodeStatusService,
    NodeStatusSnapshot,
)
from base.api_contracts.host.status import (
    NodeServiceKind as ServiceName,
)
from base.api_contracts.host.status import (
    NodeServiceState as ReadState,
)
from meiva_meta_harness.browser_http.contracts.routes import (
    STATUS_BALANCES,
    STATUS_LIVE,
    STATUS_USAGE,
)
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction

__all__ = ["NodeStatusSnapshot", "ReadState", "ServiceName", "live_node_status_router"]

# The gateway edge for host status, usage and balances: the host capability table owns the
# user bindings; this router authenticates the user session and shapes the public rows.
_NO_CACHE = {"Cache-Control": "no-store"}
_USAGE_WINDOWS = frozenset(str(hours) for hours in HOST_USAGE_WINDOWS)


def live_node_status_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_host: Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get(STATUS_LIVE)
    async def status(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Live Node Status takes no parameters", headers=_NO_CACHE)
        reply = await call_host("status", {})
        if reply.status_code != 200:
            raise HTTPException(503, "Local agent host is unavailable", headers=_NO_CACHE)
        try:
            result = _live_snapshot(LiveHostStatus.model_validate_json(bytes(reply.body)))
        except ValueError:
            raise HTTPException(
                503, "Local agent host status is unavailable", headers=_NO_CACHE
            ) from None
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    @router.get(STATUS_USAGE)
    async def usage(request: Request) -> Response:
        pairs = request.query_params.multi_items()
        if len(pairs) != 1 or pairs[0][0] != "hours":
            raise HTTPException(400, "An Agent Host usage window is required", headers=_NO_CACHE)
        raw = pairs[0][1]
        if raw not in _USAGE_WINDOWS:
            raise HTTPException(400, "Invalid Agent Host usage window", headers=_NO_CACHE)
        query = HostUsageRequest.model_validate({"hours": int(raw)})
        reply = await call_host("usage", {"hours": query.hours})
        if reply.status_code != 200:
            raise HTTPException(503, "Local Agent Host usage is unavailable", headers=_NO_CACHE)
        try:
            result = LiveHostUsage.model_validate_json(bytes(reply.body))
        except ValueError:
            raise HTTPException(
                503, "Local Agent Host usage is unavailable", headers=_NO_CACHE
            ) from None
        if result.window_hours != query.hours:
            raise HTTPException(
                503, "Local Agent Host usage window does not match", headers=_NO_CACHE
            )
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    @router.get(STATUS_BALANCES)
    async def balances(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Subscription balances take no parameters", headers=_NO_CACHE)
        reply = await call_host("balances", {})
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


def _live_snapshot(host: LiveHostStatus) -> NodeStatusSnapshot:
    seen = host.observed_at
    local = NodeStatusObservation(
        node=host.node,
        state="responding",
        observed_at=seen,
        release=host.release,
        services=(
            NodeStatusService(service="entry_gateway", state="responding", observed_at=seen),
            NodeStatusService(service="local_agent_host", state="responding", observed_at=seen),
        ),
    )
    peers: list[NodeStatusObservation] = []
    for peer in host.peers:
        observed = NodeStatusService(service="agent_host_peer", state=peer.state, observed_at=seen)
        peers.append(
            NodeStatusObservation(
                node=peer.node,
                state=peer.state,
                observed_at=seen,
                services=(observed,),
                release=peer.release,
            )
        )
    return NodeStatusSnapshot(
        scope="live_node_hosts",
        observed_at=seen,
        nodes=(local, *peers),
        unavailable_hosts=host.unavailable_hosts,
    )
