# meiva:note
# Browser HTTP gateway edge for cross-host read-only fleet activity queries.

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Response

from mmhr.browser_http.contracts.fleet_activity import FleetActivityQuery
from mmhr.browser_http.contracts.routes import FLEET_ACTIVITY
from mmhr.browser_http.contracts.user_capability import HostLocalAction

type _CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]

_NO_CACHE = {"Cache-Control": "no-store"}


def node_fleet_activity_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_host: _CallHost,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.post(FLEET_ACTIVITY)
    async def query_fleet_activity(query: FleetActivityQuery) -> Response:
        # The Host validates and forwards the opt-in diagnostics alongside the usual counters.
        reply = await call_host("fleet-activity", query.model_dump(mode="json"))
        if reply.status_code == 200:
            return Response(bytes(reply.body), media_type="application/json", headers=_NO_CACHE)
        if reply.status_code in {400, 403, 404, 409, 422}:
            return Response(
                bytes(reply.body),
                status_code=reply.status_code,
                media_type="application/json",
                headers=_NO_CACHE,
            )
        raise HTTPException(503, "Fleet activity is unavailable", headers=_NO_CACHE)

    return router
