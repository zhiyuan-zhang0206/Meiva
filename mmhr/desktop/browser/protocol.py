"""Wire types for the browser-mcp line protocol (one JSON object per line).

The per-machine daemon (`mcp_daemon`, server), the per-agent Rust bridge
(`meiva-mcp-bridge`, client), and the shared MCP daemon's in-process line client
(`base/host/net/mcp/desktop/browser.py`) speak this protocol. These TypedDicts are its single
definition so they stay in lockstep — a producer that builds a malformed envelope
is caught at construction rather than on the wire.

  Request:  {"id": 1, "method": "list_tools"}
            {"id": 2, "method": "call_tool", "tool": "click", "args": {...},
             "agent_id": "<uuid>"}   # call_tool only, optional — the calling
                                     # agent's id; keys page affinity per agent
            {"id": 0, "method": "ping"}
  Response: {"id": 1, "ok": true,  "result": ...}   # tool dicts / CallToolResult dump / None
            {"id": 2, "ok": false, "error": "message"}

The bridge normalizes MCP field names for the client. MCP has optional
members but no nullable ones, so an unset member is left out (`exclude_none`), never sent as null.
"""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from pydantic import TypeAdapter


class Request(TypedDict):
    id: int
    method: str
    tool: NotRequired[str]  # call_tool only — the upstream tool name
    args: NotRequired[dict[str, object]]  # call_tool only — the tool arguments
    agent_id: NotRequired[int]  # call_tool only, optional — keys page affinity per agent
    source_host: NotRequired[str]  # peer RPC only — originating fleet host name
    caller_alias: NotRequired[int | None]  # peer RPC only — caller's fleet alias if known
    caller_label: NotRequired[str | None]  # peer RPC only — caller's display label if known
    capture_target_path: NotRequired[str]  # peer RPC take_screenshot persistent path
    capture_file_ext: NotRequired[str]  # peer RPC take_screenshot extension


# meiva:note
# A request as the daemon reads it off the wire: every member is optional and still `object`,
# because a client is not trusted to send the shape `Request` declares. The daemon narrows each
# member it uses and answers a malformed one with an error instead of failing the connection.
class WireRequest(TypedDict, total=False):
    id: object
    method: object
    tool: object
    args: object
    agent_id: object
    source_host: object
    caller_alias: object
    caller_label: object
    capture_target_path: object
    capture_file_ext: object


WIRE_REQUEST = TypeAdapter(WireRequest)


# meiva:note
# Response is discriminated on `ok`, so `ok` and the field it guards are bound
# together: a success carries `result`, a failure carries `error`, and neither
# can be built without its partner. A reader that has checked `resp["ok"]` gets
# `result` as a present key, not a maybe-missing one.


class OkResponse(TypedDict):
    id: int | None  # echoes the request id
    ok: Literal[True]
    result: object  # tool dicts / CallToolResult dump / None


class ErrResponse(TypedDict):
    id: int | None  # echoes the request id; None when the request never parsed
    ok: Literal[False]
    error: str


Response = OkResponse | ErrResponse
