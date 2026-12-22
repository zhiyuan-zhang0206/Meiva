"""In-process Unix socket client to the per-machine MCP daemon.

The agent process talks to the shared MCP daemon (the Host's `mcp-daemon`
sidecar) over a JSON-line Unix socket — one connection per agent, with
the agent's identity riding on every request so gated servers can enforce
per-agent governance. When the daemon is absent, SDK calls fail explicitly without starting servers.

Moved out of `meiva.mcps` to keep that module under its
line budget; `meiva.mcps` re-exports these names.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Mapping
from contextlib import suppress
from uuid import UUID

from base.clock import Timers
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.mcps.config import MCPCallError, MCPConnectError, ToolInfo


# meiva:note
# One entry of the daemon's `list_tools` reply: `name` is required, `description` and `input_schema`
# may be absent (an explicit null reads as absent), and a field of the wrong type is a broken reply
# rather than a value to default. `optional_*_field` reads a wrong type as absent on purpose, so the
# checks are explicit here.
def _tool_entry(entry: object) -> ToolInfo:
    if not is_object_dict(entry):
        raise MCPConnectError("MCP daemon returned a tool entry that is not an object")
    name = entry.get("name")
    if not isinstance(name, str):
        raise MCPConnectError(f"MCP daemon returned a tool with no string name: {name!r}")
    description = entry.get("description")
    if description is None:
        description = ""
    elif not isinstance(description, str):
        raise MCPConnectError(
            f"MCP daemon returned a tool whose description is not a string: {description!r}"
        )
    schema = entry.get("input_schema")
    if schema is None:
        schema = {}
    elif not is_object_dict(schema):
        raise MCPConnectError(
            f"MCP daemon returned a tool whose input_schema is not an object: {schema!r}"
        )
    return ToolInfo(name=name, description=description, input_schema=schema)


class RemoteMCPClient:
    """Lightweight Unix socket client to MCP daemon."""

    # meiva:note
    # `timers` is the clock this client measures a request's budget on, handed down by the
    # composition root that builds the client (`boot.process_clients`): a client that read the
    # process clock itself would spend real seconds in a caller that brought its own.
    def __init__(self, socket_path: str, *, timers: Timers) -> None:
        self._socket_path = socket_path
        self._timers = timers
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._req_id = 0

    def close(self) -> None:
        """Close the daemon socket if one is open."""
        with self._lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            with suppress(OSError):
                sock.close()

    def _ensure_connected(self, timeout_seconds: float) -> socket.socket:
        if self._sock is not None:
            try:
                self._sock.sendall(b"")
                return self._sock
            except OSError:
                with suppress(OSError):
                    self._sock.close()
                self._sock = None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_seconds)
        try:
            sock.connect(self._socket_path)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            sock.close()
            raise MCPConnectError(
                f"the MCP daemon is not running: nothing listens on {self._socket_path}. On macOS"
                " the Host runs it as its mcp-daemon sidecar (deploy.sidecars in host.json);"
                " elsewhere start `python -m meiva_meta_harness.entrypoints.mcp_daemon`"
            ) from exc
        self._sock = sock
        return sock

    def _request(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        timeout_seconds: float,
        agent_id: UUID | None,
    ) -> object:
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            req = (
                json.dumps(
                    {
                        "id": req_id,
                        "method": method,
                        "params": params,
                        # The daemon forwards this to the computer-mcp service
                        # (and could forward it to any gated server): one
                        # connection = one agent, and the identity rides on
                        # every request so the service can gate per agent.
                        "agent_id": None if agent_id is None else str(agent_id),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            sock = self._ensure_connected(timeout_seconds)
            try:
                sock.sendall(req.encode("utf-8"))
                resp = self._read_response(sock, req_id, timeout_seconds=timeout_seconds)
            except BaseException as e:
                # Any failure leaves the stream in an ambiguous state: a
                # response to this request may still arrive (client deadline
                # fired while the daemon kept processing), or the stream may be
                # misaligned. A late response left in the buffer would be
                # consumed by the NEXT request. Close and forget the socket so
                # the next request reconnects fresh.
                with suppress(OSError):
                    sock.close()
                self._sock = None
                if method == "call_tool" and isinstance(e, Exception):
                    raise MCPCallError(
                        f"MCP tool result unknown for {params['server']}.{params['tool']}; "
                        f"request may have reached the daemon: {type(e).__name__}: {e}"
                    ) from e
                raise
            if not resp.get("ok"):
                raise MCPCallError(
                    f"MCP server {params['server']!r} failed: {resp.get('error', 'Unknown error')}"
                )
            return resp.get("result")

    def _read_response(
        self, sock: socket.socket, req_id: int, *, timeout_seconds: float
    ) -> dict[str, object]:
        """Read response lines until the one whose id matches `req_id`.

        Response-id matching: only the line whose id equals this request's id
        is its response. A stale line — a response to a request that timed out
        while the daemon kept processing it — or an unsolicited notification
        carries a foreign / missing id; consuming it would mis-associate the
        stream (this request gets the previous one's result, and the real
        response then shifts every later request — response cross-talk). Foreign
        lines are skipped; the unread tail stays buffered. Bounded by the same
        timeout budget as the connect phase, supplied by the caller per request.
        """
        timers = self._timers
        buf: bytes = b""
        deadline = timers.monotonic() + timeout_seconds
        while True:
            remaining = deadline - timers.monotonic()
            if remaining <= 0:
                raise MCPConnectError("MCP daemon request timeout")
            sock.settimeout(remaining)
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                raise MCPConnectError("MCP daemon request timeout") from None
            if not chunk:
                raise MCPConnectError("MCP daemon connection closed")
            buf += chunk
            while b"\n" in buf:
                parts = buf.split(b"\n", 1)
                line = parts[0]
                buf = parts[1]
                try:
                    parsed = object_of(json.loads, line.decode("utf-8"))
                except json.JSONDecodeError:
                    raise MCPConnectError("MCP daemon returned a malformed response line") from None
                if not is_object_dict(parsed):
                    raise MCPConnectError(
                        "MCP daemon returned a response line that is not an object"
                    )
                if parsed.get("id") == req_id:
                    return parsed

    def list_tools(
        self, server: str, *, timeout_seconds: float, agent_id: UUID | None
    ) -> list[ToolInfo]:
        result = self._request(
            "list_tools", {"server": server}, timeout_seconds=timeout_seconds, agent_id=agent_id
        )
        if not is_object_list(result):
            raise MCPConnectError("MCP daemon returned a tool list that is not a list")
        return [_tool_entry(entry) for entry in result]

    def call_tool(
        self,
        server: str,
        tool: str,
        args: Mapping[str, object],
        *,
        timeout_seconds: float,
        agent_id: UUID | None,
    ) -> dict[str, object]:
        result = self._request(
            "call_tool",
            {
                "server": server,
                "tool": tool,
                "args": args,
            },
            timeout_seconds=timeout_seconds,
            agent_id=agent_id,
        )
        if not is_object_dict(result):
            raise MCPCallError(f"MCP tool result for {server}.{tool} is not an object")
        return result


def connect_remote(socket_path: str, *, timers: Timers) -> RemoteMCPClient:
    """A client of the MCP daemon listening on `socket_path` (it dials on its first request)."""
    return RemoteMCPClient(socket_path, timers=timers)
