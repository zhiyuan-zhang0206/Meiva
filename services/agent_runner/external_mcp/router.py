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


def _session_headers(session_id: str | None) -> dict[str, str]:
    if not session_id:
        return {}
    return {
        "Mcp-Session-Id": session_id,
        "Access-Control-Expose-Headers": "Mcp-Session-Id",
    }


def _sse_stream_response(
    request: Request,
    hub: EventHub,
    *,
    resolved_uuid: str | None,
    session_id: str | None,
) -> StreamingResponse:
    once = request.query_params.get("once") in {"1", "true"}
    last_id_hdr = request.headers.get("last-event-id")
    after_id = int(last_id_hdr) if last_id_hdr and last_id_hdr.isdigit() else 0
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        **_session_headers(session_id),
    }

    async def event_generator() -> AsyncGenerator[str]:
        key, queue = hub.subscribe_stream(resolved_uuid)
        try:
            for item in hub.poll_since(resolved_uuid, after_id=after_id):
                yield _format_sse(item.id, item.to_wire())
            if once:
                return
            while not await request.is_disconnected():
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


def create_external_mcp_router(
    auth: McpAuthService,
    service: McpService,
    hub: EventHub,
    *,
    resolve_agent_uuid: object = None,
) -> APIRouter:
    del resolve_agent_uuid
    if service.hub is None:
        service.hub = hub
    router = APIRouter()
    router.include_router(auth.build_router())

    def _require_auth(request: Request) -> str:
        raw = auth.verify_bearer(request.headers.get("authorization"))
        if raw is None:
            raise HTTPException(
                401,
                "Unauthorized MCP client",
                headers=auth.unauthorized_headers(request),
            )
        if raw == "local-operator":
            return "gateway_token"
        return raw if raw.startswith("oauth:") else f"oauth:{raw}"

    @router.options("/mcp", status_code=204)
    async def mcp_options() -> Response:
        return Response(
            status_code=204,
            headers={
                "Allow": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, Accept, Mcp-Session-Id, Last-Event-Id, "
                    "X-Meiva-Client-Name"
                ),
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
            },
        )

    @router.post("/mcp")
    async def mcp_rpc(request: Request) -> Response:
        principal = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        client_name_hdr = request.headers.get("x-meiva-client-name")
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
        if parsed.get("method") == "initialize":
            session_id = session_id or auth.config.mint_secret()
        reply = await service.handle_jsonrpc(
            parsed,
            principal=principal,
            session_id=session_id,
            client_name_header=client_name_hdr,
        )
        headers = _session_headers(session_id)
        if reply is None:
            return Response(status_code=202, headers=headers)
        return JSONResponse(reply, headers=headers)

    @router.get("/mcp")
    async def mcp_stream(
        request: Request,
        agent_uuid: str | None = Query(None),
    ) -> Response:
        principal = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        client_name_hdr = request.headers.get("x-meiva-client-name")
        bound_uuid = await service.resolve_caller_uuid(
            principal=principal,
            session_id=session_id,
            client_name_header=client_name_hdr,
        )
        if bound_uuid is not None and agent_uuid is not None and agent_uuid != bound_uuid:
            raise HTTPException(403, "Caller is bound to a different external agent UUID")
        resolved_uuid = bound_uuid if bound_uuid is not None else agent_uuid
        return _sse_stream_response(
            request,
            hub,
            resolved_uuid=resolved_uuid,
            session_id=session_id,
        )

    @router.delete("/mcp", status_code=204)
    async def mcp_close(request: Request) -> Response:
        _ = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        service.clear_session(session_id)
        return Response(
            status_code=204,
            headers=_session_headers(session_id),
        )

    return router


def _format_sse(event_id: int, payload: dict[str, object]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return f"id: {event_id}\nevent: message\ndata: {body}\n\n"
