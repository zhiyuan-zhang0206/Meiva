"""OAuth discovery and model transport for Cloud Personal Agents."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Final

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from base.api_contracts.host.capabilities.agent.caller_identity import CALLER_IDENTITY_RECOVERY
from base.api_contracts.host.capabilities.agent.self_capability import canonical_agent_uuid
from base.api_contracts.host.transport.external_bridge import INBOX_HINT
from mmhr.browser_http.contracts.routes import MCP

from .auth import McpAuthService
from .principals import CloudMcpPrincipal, GatewayMcpPrincipal
from .protocol import McpService
from .streamable import McpSessions, rpc_response, session_headers
from .webhooks import EventHub

_SSE_KEEPALIVE_S: Final[float] = 15.0
_HINT_FRAME = "data: " + json.dumps({"event_type": INBOX_HINT}) + "\n\n"


def _sse_stream_response(
    request: Request,
    hub: EventHub,
    *,
    resolved_uuid: str,
    session_id: str | None,
    current: Callable[[], Awaitable[bool]],
) -> StreamingResponse:
    async def event_generator() -> AsyncGenerator[str]:
        queue = hub.subscribe_stream(resolved_uuid)
        try:
            yield _HINT_FRAME
            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_S)
                    frame = _HINT_FRAME
                except TimeoutError:
                    frame = ": keepalive\n\n"
                if not await current():
                    return
                yield frame
        finally:
            hub.unsubscribe_stream(resolved_uuid, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **session_headers(session_id),
        },
    )


def create_external_mcp_router(
    auth: McpAuthService,
    service: McpService,
    hub: EventHub,
) -> APIRouter:
    if service.hub is None:
        service.hub = hub
    router = APIRouter()
    router.include_router(auth.build_router(service.backend.has_mcp_inbox))
    sessions = McpSessions(auth.config.mint_secret)

    async def require_auth(request: Request) -> CloudMcpPrincipal | GatewayMcpPrincipal:
        raw = await asyncio.to_thread(auth.verify_bearer, request.headers.get("authorization"))
        if raw is None:
            raise HTTPException(
                401,
                "Unauthorized MCP client",
                headers=auth.unauthorized_headers(request),
            )
        if isinstance(raw, GatewayMcpPrincipal):
            return raw
        return CloudMcpPrincipal(raw.client_id, raw.agent_uuid, raw.wakeability)

    @router.options(MCP, status_code=204)
    async def mcp_options() -> Response:
        return Response(
            status_code=204,
            headers={
                "Allow": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, Accept, Mcp-Session-Id, X-Meiva-Agent-UUID"
                ),
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
            },
        )

    @router.post(MCP)
    async def mcp_rpc(request: Request) -> Response:
        principal = await require_auth(request)
        if principal.agent_uuid is not None and not await service.backend.has_mcp_inbox(
            principal.agent_uuid
        ):
            raise HTTPException(403, "The provisioned Cloud Personal Agent is unavailable")
        return await rpc_response(request, service, sessions, principal)

    @router.get(MCP)
    async def mcp_stream(
        request: Request,
        agent_uuid: str | None = Query(None),
    ) -> Response:
        principal = await require_auth(request)
        session_id = sessions.current(request, (principal.client_id, principal.agent_uuid))
        caller = request.headers.get("x-meiva-agent-uuid")
        try:
            given = [canonical_agent_uuid(arg) for arg in (agent_uuid, caller) if arg is not None]
        except ValueError as exc:
            raise HTTPException(400, "Invalid agent UUID") from exc
        resolved_uuid = principal.agent_uuid or (given[0] if given else None)
        if resolved_uuid is None:
            raise HTTPException(400, "Provide agent_uuid or X-Meiva-Agent-UUID")
        if any(arg != resolved_uuid for arg in given):
            raise HTTPException(403, "The requested Agent disagrees with the MCP identity")
        if not await service.backend.has_mcp_inbox(resolved_uuid):
            raise HTTPException(403, f"Unknown agent UUID. {CALLER_IDENTITY_RECOVERY}")
        await service.backend.record_contact(resolved_uuid)

        async def current() -> bool:
            try:
                fresh = await require_auth(request)
                _ = sessions.current(request, (fresh.client_id, fresh.agent_uuid))
            except HTTPException:
                return False
            return fresh == principal and await service.backend.has_mcp_inbox(resolved_uuid)

        return _sse_stream_response(
            request, hub, resolved_uuid=resolved_uuid, session_id=session_id, current=current
        )

    @router.delete(MCP, status_code=204)
    async def mcp_close(request: Request) -> Response:
        principal = await require_auth(request)
        return sessions.close(request, (principal.client_id, principal.agent_uuid))

    return router
