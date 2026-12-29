"""In-daemon client for the per-machine computer-mcp service.

The computer MCP server is fronted by the supervised `computer-mcp` daemon
(`mmhr/desktop/computer/mcp_daemon.py`) exactly like the browser one — so the MCP
daemon dials its line protocol directly instead of paying a per-agent stdio
bridge child. `connect_computer_direct()` returns a session-shaped client; each
agent connection keeps its own socket, and the daemon stamps the agent's
identity (`client_agent_id`) onto every `call_tool` so the audit stream
carries the acting agent.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from uuid import UUID

from mcp.types import CallToolResult, ListToolsResult, Tool

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.net.mcp.transport import MCPCallError, MCPConnectError, ToolInfo
from base.host.net.resilience import Policy, aretry, retry_asleep

# Snapshot results stay small (PNG metadata), but keep the same generous line
# cap as the browser direct-dial so a future inline-image tier fits.
LINE_LIMIT = 64 * 1024 * 1024

# The computer-mcp service is a supervised daemon that should already be up; a
# fresh agent may still race it on a cold cluster start, so retry the connect
# briefly before failing (mirrors the wrapper's own connect retry).
_CONNECT_ATTEMPTS = 10
_CONNECT_DELAY_S = 0.5


def _wire_agent(agent_id: UUID | None) -> str | None:
    return None if agent_id is None else str(agent_id)


class ComputerLineSession:
    """MCP-session-shaped client over the computer-mcp service's line protocol.

    `list_tools` / `call_tool` are the only methods the MCP daemon's request
    loop uses, so duck-typing the ClientSession contract is enough. The MCP
    daemon stamps `client_agent_id` (a mutable attribute, set per request from
    the calling agent's envelope) before each call; the computer daemon reads
    it off the wire.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        sock: str | None = None,
        asleep: Callable[[float], Awaitable[None]] = retry_asleep,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._asleep = asleep
        self._id = 0
        self._sock = sock  # re-dial path used when the stream desyncs
        self.client_agent_id: UUID | None = None

    async def close(self) -> None:
        await _close_writer(self._writer)

    async def _reconnect(self) -> None:
        await self.close()
        if self._sock is None:
            return
        reader, writer = await dial_computer_mcp(self._sock, asleep=self._asleep)
        self._reader = reader
        self._writer = writer
        self._id = 0

    async def _request(self, payload: Mapping[str, object], *, with_agent: bool) -> object:
        self._id += 1
        if with_agent:
            payload = {"id": self._id, **payload, "agent_id": _wire_agent(self.client_agent_id)}
        else:
            payload = {"id": self._id, **payload}
        self._writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await self._writer.drain()
        line = await self._reader.readline()
        if not line:
            raise ConnectionError("computer-mcp daemon closed the connection")
        try:
            resp = object_of(json.loads, line)
        except json.JSONDecodeError as e:
            await self._reconnect()
            raise RuntimeError(
                f"computer-mcp daemon returned a corrupted line; "
                f"connection rebuilt — retry the call: {e}"
            ) from e
        if not is_object_dict(resp):
            await self._reconnect()
            raise RuntimeError(
                "computer-mcp daemon returned a response that is not an object; "
                "connection rebuilt — retry the call"
            )
        if resp.get("id") != self._id:
            req_id = self._id
            await self._reconnect()
            raise RuntimeError(
                f"computer-mcp daemon response id {resp.get('id')} != request "
                f"{req_id}; connection rebuilt — retry the call"
            )
        if resp["ok"] is False:
            raise RuntimeError(resp.get("error", "computer-mcp daemon error"))
        return resp["result"]

    async def list_tools(self) -> ListToolsResult:
        result = await self._request({"method": "list_tools"}, with_agent=False)
        if not is_object_list(result):
            raise RuntimeError("computer-mcp daemon returned a tool list that is not a list")
        return ListToolsResult(tools=[Tool.model_validate(entry) for entry in result])

    async def call_tool(self, name: str, args: Mapping[str, object]) -> CallToolResult:
        return CallToolResult.model_validate(
            await self._request(
                {"method": "call_tool", "tool": name, "args": args}, with_agent=True
            )
        )


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with suppress(OSError):  # the socket is already gone: reset / broken pipe on close
        await writer.wait_closed()


async def dial_computer_mcp(
    sock: str, *, asleep: Callable[[float], Awaitable[None]] = retry_asleep
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    policy = Policy(
        max_attempts=_CONNECT_ATTEMPTS,
        backoff=lambda attempt: _CONNECT_DELAY_S,  # noqa: ARG005 — Backoff keyword name
        jitter="none",
        jitter_span=1.0,
        classify=lambda exc: isinstance(exc, (FileNotFoundError, ConnectionRefusedError)),
        idempotent=True,
        respect_retry_after=False,
        on_final_failure=None,
    )

    async def once() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_unix_connection(path=sock, limit=LINE_LIMIT)

    last: OSError | None = None
    try:
        return await aretry(policy, asleep=asleep)(once)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        last = exc
    raise ConnectionError(f"computer-mcp daemon not reachable at {sock}: {last}")


# meiva:note
# Dial the computer-mcp service socket `sock`; return (session, stack). Mirrors `base.host.net.mcp.desktop.browser.connect_browser_direct`: the returned stack is empty (the socket is the whole connection; nothing to close beyond the session's own writer), kept for interface parity with the stdio path.
async def connect_computer_direct(
    sock: str, *, asleep: Callable[[float], Awaitable[None]] = retry_asleep
) -> tuple[ComputerLineSession, AsyncExitStack]:
    reader, writer = await dial_computer_mcp(sock, asleep=asleep)
    return ComputerLineSession(reader, writer, sock=sock, asleep=asleep), AsyncExitStack()


def _sync_computer_request(
    sock_path: Path, payload: Mapping[str, object], *, timeout_seconds: float
) -> object:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout_seconds)
            conn.connect(str(sock_path))
            conn.sendall((json.dumps({"id": 1, **payload}, ensure_ascii=False) + "\n").encode())
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk or total > LINE_LIMIT:
                    break
    except OSError as exc:
        raise MCPConnectError(f"computer-mcp daemon not reachable at {sock_path}: {exc}") from exc
    line = b"".join(chunks).split(b"\n", 1)[0]
    if not line:
        raise MCPConnectError(f"computer-mcp daemon at {sock_path} closed the connection")
    try:
        resp = object_of(json.loads, line)
    except json.JSONDecodeError as exc:
        raise MCPCallError(f"computer-mcp daemon returned invalid JSON: {exc}") from exc
    if not is_object_dict(resp):
        raise MCPCallError("computer-mcp daemon returned a non-object response")
    if resp.get("ok") is False:
        raise MCPCallError(str(resp.get("error", "computer-mcp daemon error")))
    return resp.get("result")


class DirectComputerClient:
    def __init__(
        self,
        socket_path: Path,
        *,
        timeout_seconds: float = 60.0,
        agent_id_resolver: Callable[[], UUID | None] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.timeout_seconds = timeout_seconds
        self._agent_id_resolver = agent_id_resolver

    def list_tools(
        self, server: str, *, timeout_seconds: float, agent_id: UUID | None
    ) -> list[ToolInfo]:
        del server, agent_id
        raw = _sync_computer_request(
            self.socket_path, {"method": "list_tools"}, timeout_seconds=timeout_seconds
        )
        if not is_object_list(raw):
            raise MCPCallError("computer-mcp daemon returned a tool list that is not a list")
        tools: list[ToolInfo] = []
        for entry in raw:
            if not is_object_dict(entry) or not isinstance(entry.get("name"), str):
                continue
            raw_schema = entry.get("inputSchema")
            raw_alt = entry.get("input_schema")
            schema: dict[str, object] = (
                raw_schema
                if is_object_dict(raw_schema)
                else (raw_alt if is_object_dict(raw_alt) else {})
            )
            desc = entry.get("description")
            tools.append(
                ToolInfo(
                    name=str(entry["name"]),
                    description=desc if isinstance(desc, str) else "",
                    input_schema=schema,
                )
            )
        return tools

    def call_tool(
        self,
        server: str,
        tool: str,
        args: Mapping[str, object],
        *,
        timeout_seconds: float,
        agent_id: UUID | None,
    ) -> dict[str, object]:
        del server
        effective_agent_id = (
            agent_id
            if agent_id is not None
            else (None if self._agent_id_resolver is None else self._agent_id_resolver())
        )
        payload: dict[str, object] = {
            "method": "call_tool",
            "tool": tool,
            "args": dict(args),
            "agent_id": _wire_agent(effective_agent_id),
        }
        raw = _sync_computer_request(self.socket_path, payload, timeout_seconds=timeout_seconds)
        if not is_object_dict(raw):
            raise MCPCallError("computer-mcp daemon returned a non-object tool result")
        return raw
