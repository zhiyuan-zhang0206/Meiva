# meiva:note
# Browser HTTP gateway edge for cross-host read-only user message queries.

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Response

from meiva_meta_harness.browser_http.contracts.routes import USER_MESSAGES
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction
from meiva_meta_harness.browser_http.contracts.user_messages import UserMessagesQuery

type _CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]

_NO_CACHE = {"Cache-Control": "no-store"}


def node_user_messages_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_host: _CallHost,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.post(USER_MESSAGES)
    async def query_user_messages(query: UserMessagesQuery) -> Response:
        reply = await call_host("user-messages", query.model_dump(mode="json"))
        if reply.status_code == 200:
            return Response(bytes(reply.body), media_type="application/json", headers=_NO_CACHE)
        if reply.status_code in {400, 403, 404, 409, 422}:
            return Response(
                bytes(reply.body),
                status_code=reply.status_code,
                media_type="application/json",
                headers=_NO_CACHE,
            )
        raise HTTPException(503, "User messages are unavailable", headers=_NO_CACHE)

    return router
