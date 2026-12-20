from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Final

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from base.api_contracts.host.caller_identity import CALLER_IDENTITY_RECOVERY
from base.api_contracts.host.self_capability import canonical_agent_uuid
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.contracts.routes import MCP

from .auth import McpAuthService
from .client_inbox import PAIRING_HEADER, ClientInbox, ClientScope, client_stream_key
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
    resolved_uuid: str,
    session_id: str | None,
    current: Callable[[], Awaitable[bool]] | None = None,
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
        key, queue = hub.subscribe_stream(resolved_uuid, coalesce=current is not None)
        try:
            if current is None:
                for item in hub.poll_since(resolved_uuid, after_id=after_id):
                    yield _format_sse(item.id, item.to_wire())
            elif await current():
                yield ": subscribed\n\n"
            else:
                return
            if once:
                return
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_S)
                except TimeoutError:
                    if current is not None and not await current():
                        return
                    yield ": keepalive\n\n"
                    continue
                if current is not None:
                    if not await current():
                        return
                    yield 'data: {"event_type":"inbox_hint"}\n\n'
                else:
                    yield _format_sse(event.id, event.to_wire())
        finally:
            hub.unsubscribe_stream(key, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=headers,
    )


async def _client_stream(
    request: Request,
    hub: EventHub,
    inbox: ClientInbox | None,
    *,
    resolved_uuid: str,
    binding_id: str | None,
    session_id: str | None,
) -> Response | None:
    pairing = request.headers.get(PAIRING_HEADER)
    if binding_id is not None or pairing is not None:
        if inbox is None or not binding_id or not pairing:
            raise HTTPException(403, "Client binding unavailable")
        scope = ClientScope(resolved_uuid, binding_id, pairing)

        async def current() -> bool:
            try:
                await inbox.check(scope)
            except (PermissionError, RuntimeError, ValueError):
                return False
            return True

        if not await current():
            raise HTTPException(403, "Client binding unavailable")
        return _sse_stream_response(
            request,
            hub,
            resolved_uuid=client_stream_key(scope.agent_uuid, scope.binding_id),
            session_id=session_id,
            current=current,
        )
    if inbox is not None and await inbox.selected(resolved_uuid):
        raise HTTPException(403, "The client inbox requires its current binding")
    return None


def create_external_mcp_router(
    auth: McpAuthService,
    service: McpService,
    hub: EventHub,
) -> APIRouter:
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
        if raw == "local-user":
            return "gateway_token"
        return raw if raw.startswith("oauth:") else f"oauth:{raw}"

    @router.options(MCP, status_code=204)
    async def mcp_options() -> Response:
        return Response(
            status_code=204,
            headers={
                "Allow": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, Accept, Mcp-Session-Id, Last-Event-Id, "
                    f"X-Meiva-Agent-UUID, {PAIRING_HEADER}"
                ),
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
            },
        )

    @router.post(MCP)
    async def mcp_rpc(request: Request) -> Response:
        principal = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        caller_header = request.headers.get("x-meiva-agent-uuid")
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
            caller_header=caller_header,
            client_pairing=request.headers.get(PAIRING_HEADER),
        )
        headers = _session_headers(session_id)
        if reply is None:
            return Response(status_code=202, headers=headers)
        return JSONResponse(reply, headers=headers)

    @router.get(MCP)
    async def mcp_stream(
        request: Request,
        agent_uuid: str | None = Query(None),
        binding_id: str | None = Query(None),
    ) -> Response:
        _ = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        caller = request.headers.get("x-meiva-agent-uuid")
        if caller is None and agent_uuid is None:
            raise HTTPException(400, "Provide agent_uuid or X-Meiva-Agent-UUID.")
        try:
            resolved_uuid = canonical_agent_uuid(caller if caller is not None else agent_uuid or "")
            query_uuid = None if agent_uuid is None else canonical_agent_uuid(agent_uuid)
        except ValueError as exc:
            raise HTTPException(400, "Invalid agent UUID.") from exc
        if query_uuid is not None and resolved_uuid != query_uuid:
            raise HTTPException(403, "X-Meiva-Agent-UUID disagrees with agent_uuid")
        scoped = await _client_stream(
            request,
            hub,
            service.client_inbox,
            resolved_uuid=resolved_uuid,
            binding_id=binding_id,
            session_id=session_id,
        )
        if scoped is not None:
            return scoped
        if not await service.backend.has_mcp_inbox(resolved_uuid):
            raise HTTPException(403, f"Unknown agent UUID. {CALLER_IDENTITY_RECOVERY}")
        return _sse_stream_response(
            request,
            hub,
            resolved_uuid=resolved_uuid,
            session_id=session_id,
        )

    @router.delete(MCP, status_code=204)
    async def mcp_close(request: Request) -> Response:
        _ = _require_auth(request)
        session_id = request.headers.get("mcp-session-id")
        return Response(
            status_code=204,
            headers=_session_headers(session_id),
        )

    return router


def _format_sse(event_id: int, payload: dict[str, object]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return f"id: {event_id}\nevent: message\ndata: {body}\n\n"
