"""Model transport for explicitly claimed Local Bridged Agents."""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request, Response

from meiva_meta_harness.browser_http.contracts.routes import MCP_LOCAL

from .principals import LocalMcpPrincipal
from .protocol import McpService
from .streamable import McpSessions, rpc_response


def create_local_mcp_router(
    service: McpService,
    *,
    authenticate: Callable[[str | None], Awaitable[LocalMcpPrincipal | None]],
    mint_secret: Callable[[], str],
) -> APIRouter:
    router = APIRouter()
    sessions = McpSessions(mint_secret)

    async def require_auth(request: Request) -> LocalMcpPrincipal:
        principal = await authenticate(request.headers.get("authorization"))
        if principal is None:
            raise HTTPException(401, "Unauthorized Local Bridged MCP client")
        return principal

    @router.post(MCP_LOCAL)
    async def local_rpc(request: Request) -> Response:
        principal = await require_auth(request)
        return await rpc_response(request, service, sessions, principal)

    @router.delete(MCP_LOCAL, status_code=204)
    async def local_close(request: Request) -> Response:
        principal = await require_auth(request)
        return sessions.close(request, (principal.client_id, principal.agent_uuid))

    return router
