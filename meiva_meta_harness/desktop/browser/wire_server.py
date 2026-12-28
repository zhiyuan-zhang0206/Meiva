# meiva:link meiva_meta_harness/desktop/browser/docs/operations.md

from __future__ import annotations

import asyncio
import json
from typing import Protocol
from uuid import UUID

from mcp.types import CallToolResult

from base.api_contracts.host.desktop_mcp import (
    validate_capture_target_path,
    validate_host_arg,
)
from base.api_contracts.identity import parse_agent_uuid
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.desktop.browser.mcp_upstream import UPSTREAM_DOWN_MSG
from meiva_meta_harness.desktop.browser.page_lifecycle import PageDaemon
from meiva_meta_harness.desktop.browser.protocol import WIRE_REQUEST, Response, WireRequest
from meiva_meta_harness.desktop.peer_forward import require_no_nested_host


class WireBrowser(PageDaemon, Protocol):
    dead: asyncio.Event

    async def list_tools(self) -> list[dict[str, object]]: ...

    async def call_tool_for_agent(
        self, name: str, args: dict[str, object], agent_id: UUID
    ) -> CallToolResult: ...

    async def call_tool_from_peer(
        self,
        name: str,
        args: dict[str, object],
        agent_id: UUID | None,
        source_host: str,
        *,
        capture_target_path: str | None = None,
        capture_file_ext: str | None = None,
    ) -> CallToolResult: ...


async def _call_tool_response(
    daemon: WireBrowser, req: WireRequest, req_id: int | None, conn_page: int | None
) -> tuple[Response, int | None]:
    tool = req.get("tool")
    if not isinstance(tool, str) or not tool:
        error = "call_tool requires a non-empty 'tool' name"
        return {"id": req_id, "ok": False, "error": error}, conn_page
    raw_args = req.get("args")
    if raw_args is not None and not is_object_dict(raw_args):
        return {"id": req_id, "ok": False, "error": "args must be an object"}, conn_page
    args = raw_args or {}
    raw_agent = req.get("agent_id")
    agent_id = parse_agent_uuid(raw_agent) if isinstance(raw_agent, str) else None
    if raw_agent is not None and agent_id is None:
        raise ValueError("agent_id must be an Agent UUID")
    raw_source = req.get("source_host")
    source_host = validate_host_arg(raw_source) if raw_source is not None else None
    require_no_nested_host(args, source_host=source_host)
    if source_host is not None:
        raw_target_path = req.get("capture_target_path")
        target_path = (
            validate_capture_target_path(raw_target_path)
            if isinstance(raw_target_path, str)
            else None
        )
        raw_ext = req.get("capture_file_ext")
        file_ext = raw_ext if isinstance(raw_ext, str) else None
        result = await daemon.call_tool_from_peer(
            tool,
            args,
            agent_id,
            source_host,
            capture_target_path=target_path,
            capture_file_ext=file_ext,
        )
    elif agent_id is not None:
        result = await daemon.call_tool_for_agent(tool, args, agent_id)
    else:
        result, conn_page = await daemon.call_tool(tool, args, conn_page)
    return {
        "id": req_id,
        "ok": True,
        "result": result.model_dump(mode="json", by_alias=True, exclude_none=True),
    }, conn_page


async def _respond(
    daemon: WireBrowser,
    req: WireRequest,
    req_id: int | None,
    method: str | None,
    conn_page: int | None,
) -> tuple[Response, int | None]:
    try:
        if method == "list_tools":
            return {"id": req_id, "ok": True, "result": await daemon.list_tools()}, conn_page
        if method == "call_tool":
            return await _call_tool_response(daemon, req, req_id, conn_page)
        return {"id": req_id, "ok": False, "error": f"Unknown method: {method}"}, conn_page
    except Exception as e:
        return {"id": req_id, "ok": False, "error": f"{type(e).__name__}: {e}"}, conn_page


async def serve_line(
    line: bytes,
    writer: asyncio.StreamWriter,
    daemon: WireBrowser | None,
    conn_page: int | None,
) -> int | None:
    try:
        req = WIRE_REQUEST.validate_json(line)
    except ValueError as e:
        _write(writer, {"id": None, "ok": False, "error": f"JSON parse error: {e}"})
        await writer.drain()
        return conn_page

    raw_id = req.get("id")
    req_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    raw_method = req.get("method")
    method = raw_method if isinstance(raw_method, str) else None

    if method in {"ping", "status"}:
        ready = daemon is not None and not daemon.dead.is_set()
        _write(writer, {"id": req_id, "ok": True, "result": ready if method == "status" else None})
        await writer.drain()
        return conn_page

    if daemon is None or daemon.dead.is_set():
        _write(writer, {"id": req_id, "ok": False, "error": UPSTREAM_DOWN_MSG})
        await writer.drain()
        return conn_page

    resp, conn_page = await _respond(daemon, req, req_id, method, conn_page)
    _write(writer, resp)
    await writer.drain()
    return conn_page


def _write(writer: asyncio.StreamWriter, obj: Response) -> None:
    writer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
