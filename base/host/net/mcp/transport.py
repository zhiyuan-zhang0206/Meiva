"""Error and tool contracts used by the MCP clients and daemon transports."""

from __future__ import annotations

from typing import TypedDict

# The daemon and its clients wait the same bound for stdio startup or a static-auth handshake.
MCP_CONNECT_TIMEOUT_SECONDS = 60.0


# meiva:link meiva/mcps/docs/mcps.md
class MCPError(Exception):
    pass


class MCPConnectError(MCPError):
    pass


class MCPCallError(MCPError):
    pass


class ToolInfo(TypedDict):
    name: str
    description: str
    input_schema: dict[str, object]
