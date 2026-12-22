"""Model transport for the sessions running on this machine."""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request, Response

from meiva_meta_harness.browser_http.contracts.routes import MCP_LOCAL

from .principals import LocalMcpPrincipal
from .protocol import McpService
from .streamable import rpc_response


# meiva:note
# Stateless on purpose: a session open across a Host restart keeps working, because there is no
# transport session for the new process to have forgotten.
def create_local_mcp_router(
    service: McpService, *, admits: Callable[[str], Awaitable[bool]]
) -> APIRouter:
    router = APIRouter()

    @router.post(MCP_LOCAL)
    async def local_rpc(request: Request) -> Response:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.casefold() != "bearer" or not token or not await admits(token):
            raise HTTPException(401, "Invalid local Meiva token")
        return await rpc_response(request, service, None, LocalMcpPrincipal())

    return router
