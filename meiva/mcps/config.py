from meiva.support.packages.mcp_config import (
    MCPCallError,
    MCPConnectError,
    MCPError,
    MCPServerNotFound,
    MCPToolNotFound,
    ToolInfo,
    builtin_mcp_paths,
    is_transport_error,
    load_mcp_config,
    machine_config_path,
    read_servers,
    server_cwd,
    server_url,
    validate_requirements,
)

# meiva:note
# How long an MCP server may take to connect (a stdio launch or a static-auth handshake); the
# daemon and every SDK client wait the same bound.
MCP_CONNECT_TIMEOUT_SECONDS = 60.0

__all__ = [
    "MCP_CONNECT_TIMEOUT_SECONDS",
    "MCPCallError",
    "MCPConnectError",
    "MCPError",
    "MCPServerNotFound",
    "MCPToolNotFound",
    "ToolInfo",
    "builtin_mcp_paths",
    "is_transport_error",
    "load_mcp_config",
    "machine_config_path",
    "read_servers",
    "server_cwd",
    "server_url",
    "validate_requirements",
]
