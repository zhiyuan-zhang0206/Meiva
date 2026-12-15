from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Final

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .auth import McpAuthService
from .protocol import McpService
from .webhooks import EventHub

_SSE_KEEPALIVE_S: Final[float] = 15.0


def create_external_mcp_router(
    auth: McpAuthService,
    service: McpService,
    hub: EventHub,
    *,
    resolve_agent_uuid: object = None,
) -> APIRouter:
    del resolve_agent_uuid
    router = APIRouter()
    router.include_router(auth.build_router())

    def _require_auth(request: Request) -> str:
        principal = auth.verify_bearer(request.headers.get("authorization"))
        if principal is None:
            raise HTTPException(
                401,
                "Unauthorized MCP client",
                headers=auth.unauthorized_headers(request),
            )
        return principal

    def _session_headers(session_id: str | None) -> dict[str, str]:
        if not session_id:
            return {}
        return {
            "Mcp-Session-Id": session_id,
            "Access-Control-Expose-Headers": "Mcp-Session-Id",
        }

    @router.options("/mcp", status_code=204)
    async def mcp_options() -> Response:
        return Response(
            status_code=204,
            headers={
                "Allow": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, Accept, Mcp-Session-Id, Last-Event-Id"
                ),
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
            },
        )

    @router.post("/mcp")
    async def mcp_rpc(request: Request) -> Response:
        _ = _require_auth(request)
        raw = await request.body()
        try:
            parsed = object_of(json.loads, raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                status_code=400,
            )
        if not is_object_dict(parsed):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Expected JSON-RPC object"},
                },
                status_code=400,
            )
        reply = await service.handle_jsonrpc(parsed)
        session_id = request.headers.get("mcp-session-id")
        if parsed.get("method") == "initialize" and reply is not None and "result" in reply:
            session_id = auth.config.mint_secret()
        headers = _session_headers(session_id)
        if reply is None:
            return Response(status_code=202, headers=headers)
        return JSONResponse(reply, headers=headers)

    @router.get("/mcp")
    async def mcp_stream(
        request: Request,
        agent_uuid: str | None = Query(None),
    ) -> Response:
        _ = _require_auth(request)
        once = request.query_params.get("once") in {"1", "true"}
        last_id_hdr = request.headers.get("last-event-id")
        after_id = int(last_id_hdr) if last_id_hdr and last_id_hdr.isdigit() else 0
        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **_session_headers(request.headers.get("mcp-session-id")),
        }

        async def event_generator() -> AsyncGenerator[str]:
            key, queue = hub.subscribe_stream(agent_uuid)
            try:
                backlog = hub.poll_since(agent_uuid, after_id=after_id)
                for item in backlog:
                    yield _format_sse(item.id, item.to_wire())
                if once:
                    return
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_S)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield _format_sse(event.id, event.to_wire())
            finally:
                hub.unsubscribe_stream(key, queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers=headers,
        )

    @router.delete("/mcp", status_code=204)
    async def mcp_close(request: Request) -> Response:
        _ = _require_auth(request)
        return Response(
            status_code=204,
            headers=_session_headers(request.headers.get("mcp-session-id")),
        )

    return router


def _format_sse(event_id: int, payload: dict[str, object]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return f"id: {event_id}\nevent: message\ndata: {body}\n\n"
