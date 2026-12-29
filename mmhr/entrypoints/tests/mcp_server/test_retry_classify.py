from __future__ import annotations

import errno

from mmhr.entrypoints.mcp_daemon.guards import is_transport_error


def test_native_transport_errno_is_retryable() -> None:
    assert is_transport_error(OSError(errno.EPIPE, "transport unavailable")) is True


def test_unrelated_io_failure_is_not_a_transport_retry() -> None:
    assert is_transport_error(PermissionError(errno.EACCES, "permission denied")) is False
    assert is_transport_error(FileNotFoundError(errno.ENOENT, "missing configuration")) is False


def test_is_transport_error_mcp_error_follows_a_chain_of_causes() -> None:
    from mcp import MCPError

    inner = MCPError(-1, "inner")
    inner.__cause__ = ConnectionResetError()
    outer = MCPError(-1, "outer")
    outer.__cause__ = inner
    assert is_transport_error(outer) is True


# meiva:note
# The mcp SDK raises `MCPError(CONNECTION_CLOSED)` `from None` when the stdio peer's read loop hits EOF — the __cause__ probe alone missed it, so the daemon never rebuilt the dead session. The code must count as a transport error regardless of __cause__.
def test_is_transport_error_mcp_error_connection_closed_no_cause() -> None:
    from mcp import MCPError
    from mcp.types import CONNECTION_CLOSED

    assert is_transport_error(MCPError(CONNECTION_CLOSED, "Connection closed")) is True


# meiva:note
# REQUEST_TIMEOUT is the client-side synthesis for a wedged session — same treatment as CONNECTION_CLOSED (parity with the browser-mcp daemon).
def test_is_transport_error_mcp_error_request_timeout_no_cause() -> None:
    from mcp import MCPError
    from mcp.types import REQUEST_TIMEOUT

    assert is_transport_error(MCPError(REQUEST_TIMEOUT, "Timed out")) is True


# meiva:note
# A server-returned JSON-RPC error (invalid params / unknown tool) must not trigger a reconnect — retrying would double-run a side-effectful tool.
def test_is_transport_error_mcp_error_tool_code_no_cause() -> None:
    from mcp import MCPError
    from mcp.types import INVALID_PARAMS

    assert is_transport_error(MCPError(INVALID_PARAMS, "Bad args")) is False


def test_is_transport_error_anyio_closed_resource() -> None:
    from anyio import ClosedResourceError

    assert is_transport_error(ClosedResourceError()) is True
