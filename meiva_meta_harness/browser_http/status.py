from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from base.api_contracts.host.status import (
    HOST_USAGE_WINDOWS,
    HostUsageRequest,
    LiveHostUsage,
    LiveSubscriptionBalances,
)
from meiva_meta_harness.browser_http.contracts.routes import (
    STATUS_BALANCES,
    STATUS_BALANCES_REFRESH,
    STATUS_USAGE,
)
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction

# The gateway edge for usage and balances: the host capability table owns the
# user bindings; this router authenticates the user session and shapes the public rows.
_NO_CACHE = {"Cache-Control": "no-store"}
_USAGE_WINDOWS = frozenset(str(hours) for hours in HOST_USAGE_WINDOWS)


def live_node_status_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_host: Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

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

    @router.post(STATUS_BALANCES_REFRESH)
    async def balances_refresh(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Subscription balances take no parameters", headers=_NO_CACHE)
        reply = await call_host("balances/refresh", {})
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
