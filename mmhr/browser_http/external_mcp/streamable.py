"""Shared transport for surface-scoped MCP JSON-RPC sessions."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .principals import SurfacePrincipal
from .protocol import McpService

_SESSION_CAPACITY = 4096


class _RpcReply(JSONResponse):
    """A tool result can hold half of an emoji, which UTF-8 cannot: that half becomes `?`.

    The tool has run by now, so the rest of its result has to arrive.
    """

    def render(self, content: object) -> bytes:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return text.encode("utf-8", errors="replace")


def session_headers(session_id: str | None) -> dict[str, str]:
    if session_id is None:
        return {}
    return {
        "Mcp-Session-Id": session_id,
        "Access-Control-Expose-Headers": "Mcp-Session-Id",
    }


@dataclass(slots=True)
class McpSessions:
    mint_secret: Callable[[], str]
    _owners: dict[str, tuple[str, str | None]] = field(default_factory=dict)

    def current(self, request: Request, principal: tuple[str, str | None]) -> str | None:
        session_id = request.headers.get("mcp-session-id")
        if session_id is not None and self._owners.get(session_id) != principal:
            raise HTTPException(404, "Unknown MCP session")
        return session_id

    def close(self, request: Request, principal: tuple[str, str | None]) -> Response:
        session_id = self.current(request, principal)
        if session_id is not None:
            del self._owners[session_id]
        return Response(status_code=204, headers=session_headers(session_id))

    def initialize(self, principal: tuple[str, str | None]) -> str:
        if len(self._owners) >= _SESSION_CAPACITY:
            del self._owners[next(iter(self._owners))]
        session_id = self.mint_secret()
        self._owners[session_id] = principal
        return session_id


async def rpc_response(
    request: Request,
    service: McpService,
    sessions: McpSessions | None,
    principal: SurfacePrincipal,
) -> Response:
    """Answer one JSON-RPC message; a surface without `sessions` is stateless."""
    owner = (principal.client_id, principal.agent_uuid)
    session_id = None if sessions is None else sessions.current(request, owner)
    raw = await request.body()
    try:
        parsed = object_of(json.loads, raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}},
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
    reply = await service.handle_jsonrpc(
        parsed,
        caller_header=request.headers.get("x-meiva-agent-uuid"),
        surface_principal=principal,
    )
    if reply is None:
        return Response(status_code=202, headers=session_headers(session_id))
    if parsed.get("method") == "initialize" and session_id is None and sessions is not None:
        session_id = sessions.initialize(owner)
    return _RpcReply(reply, headers=session_headers(session_id))
