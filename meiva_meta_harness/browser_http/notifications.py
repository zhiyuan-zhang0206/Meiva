"""The browser-origin notification snapshot route polled by the desktop bridge."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Request, Response

from meiva_meta_harness.browser_http.contracts.routes import NOTIFICATIONS
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction


def node_notifications_router(
    authenticate: Callable[[Request], None],
    call_host: Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get(NOTIFICATIONS)
    async def notifications() -> Response:
        reply = await call_host("notifications", {})
        reply.headers["Cache-Control"] = "no-store"
        return reply

    return router
