"""In-daemon client for the per-machine browser-mcp service.

`_connect_browser_direct()` dials the service's line protocol from inside the
MCP daemon and returns a session-shaped client. No child process is involved; each agent connection keeps its own socket. The
calling agent's id rides on every request (`client_agent_id`), so the
service's page affinity is keyed per AGENT, not per connection — an exec
subprocess child re-connecting mid-turn lands on the same tab the agent
process selected.

The session self-heals a desynced stream (a response whose id does not match
the request): it rebuilds the socket and restarts the id counter, so one lost
or corrupted response line can never brick the connection for good.
"""

from __future__ import annotations

import asyncio
import errno
import json
import socket
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from uuid import UUID

from mcp.types import CallToolResult, ListToolsResult, Tool

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.net.resilience import Policy, aretry, retry_asleep
from meiva.mcps.config import MCPCallError, MCPConnectError, ToolInfo
from meiva.support.lifecycle import release_agent_chrome_pages as release_agent_chrome_pages

# A single tool result (screenshot / DOM snapshot) can be multi-MB on one
# line; lift the stream buffer cap well above StreamReader's 64KiB default
# (same limit as the wrapper and the browser daemon).
from .browser_port import BrowserFactory, BrowserSession

LINE_LIMIT = 64 * 1024 * 1024

# The browser-mcp service is a supervised daemon that should already be up; a
# fresh agent may still race it on a cold cluster start, so retry the connect
# briefly before failing (mirrors the wrapper's own connect retry).
CONNECT_ATTEMPTS = 10
CONNECT_DELAY_S = 0.5


class BrowserLineSession:
    """MCP-session-shaped client over the browser-mcp service's line protocol.

    Replaces the per-agent `meiva_meta_harness.desktop.browser.mcp_wrapper` stdio bridge: the
    browser daemon already owns the single chrome-devtools-mcp upstream, so
    this process-less connection is all the daemon needs to expose the same
    tools. `list_tools` / `call_tool` are the only methods the MCP daemon's
    request loop uses, so duck-typing the ClientSession contract is enough.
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
        # Re-dial path used when the stream desyncs; None (test sessions) means
        # the session cannot rebuild itself.
        self._sock = sock
        # Set by the daemon before each call (mirrors ComputerLineSession):
        # the calling agent's id, carried on every request so the service keys
        # page affinity per agent instead of per connection.
        self.client_agent_id: UUID | None = None

    async def close(self) -> None:
        """Close the current socket; the service reads this as the connection
        ending (the agent's page affinity survives in the per-agent registry —
        it is keyed by agent id, not by socket)."""
        await _close_writer(self._writer)

    async def _reconnect(self) -> None:
        """Drop the desynced socket and dial a fresh one (ids restart at 1).

        Without an agent id the service treats each connection as its own
        page-affinity context, so affinity is lost here: the caller's next
        page-scoped call gets the service's no-page error and re-navigates.
        With `client_agent_id` set the service keys affinity per agent, and
        the rebuilt connection re-adopts the agent's page on its next call.
        Either way the alternative — a permanently broken connection — is
        worse.
        """
        await self.close()
        if self._sock is None:
            return  # constructed without a re-dial path (unit tests)
        reader, writer = await dial_browser_mcp(self._sock, asleep=self._asleep)
        self._reader = reader
        self._writer = writer
        self._id = 0

    async def _request(self, payload: Mapping[str, object]) -> object:
        self._id += 1
        payload = {"id": self._id, **payload}
        self._writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await self._writer.drain()
        line = await self._reader.readline()
        if not line:
            raise ConnectionError("browser-mcp daemon closed the connection")
        try:
            resp = object_of(json.loads, line)
        except json.JSONDecodeError as e:
            # A corrupt line means the stream is no longer line-aligned; no
            # amount of waiting realigns it. Rebuild and fail loud.
            await self._reconnect()
            raise RuntimeError(
                f"browser-mcp daemon returned a corrupted line; "
                f"connection rebuilt — retry the call: {e}"
            ) from e
        # meiva:note
        # A line that parses but is not an object is the same class of desync as a corrupt one:
        # the stream cannot be trusted, so the connection is rebuilt here too.
        if not is_object_dict(resp):
            await self._reconnect()
            raise RuntimeError(
                "browser-mcp daemon returned a response that is not an object; "
                "connection rebuilt — retry the call"
            )
        # One connection = one in-flight request (the service serves each
        # connection serially), so ids must arrive in order; a mismatch means
        # the stream desynced — fail loud, never hand back another call's
        # result, but rebuild the connection so the next call works instead
        # of poisoning this session forever.
        if resp.get("id") != self._id:
            # Capture before the rebuild: _reconnect resets the counter.
            req_id = self._id
            await self._reconnect()
            raise RuntimeError(
                f"browser-mcp daemon response id {resp.get('id')} != request "
                f"{req_id}; connection rebuilt — retry the call"
            )
        if resp["ok"] is False:
            raise RuntimeError(resp.get("error", "browser-mcp daemon error"))
        return resp["result"]

    async def list_tools(self) -> ListToolsResult:
        # The service returns a bare tool-dict list (the wrapper validates each
        # entry the same way); wrap it in the SDK result shape the daemon's
        # request loop consumes (.tools).
        result = await self._request({"method": "list_tools"})
        if not is_object_list(result):
            raise RuntimeError("browser-mcp daemon returned a tool list that is not a list")
        return ListToolsResult(tools=[Tool.model_validate(entry) for entry in result])

    async def call_tool(self, name: str, args: Mapping[str, object]) -> CallToolResult:
        payload: dict[str, object] = {"method": "call_tool", "tool": name, "args": args}
        if self.client_agent_id is not None:
            payload["agent_id"] = str(self.client_agent_id)
        return CallToolResult.model_validate(await self._request(payload))


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    """Close one browser-mcp socket connection; the service reads this as the
    connection ending (releasing its page-affinity context for this agent)."""
    writer.close()
    with suppress(OSError):  # the socket is already gone: reset / broken pipe on close
        await writer.wait_closed()


# meiva:note
# Dial the browser-mcp service's unix socket, retrying briefly while the socket is not yet bound
# on a cold cluster start.
async def dial_browser_mcp(
    sock: str,
    *,
    attempts: int = CONNECT_ATTEMPTS,
    delay_s: float = CONNECT_DELAY_S,
    asleep: Callable[[float], Awaitable[None]] = retry_asleep,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    policy = Policy(
        max_attempts=attempts,
        backoff=lambda attempt: delay_s,  # noqa: ARG005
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
    raise ConnectionError(f"browser-mcp daemon not reachable at {sock}: {last}")


# meiva:note
# Line-protocol connection to the browser-mcp service of `home` on `cdp_port` (no subprocess). Returns (session, stack); the caller owns the stack, and closing it drops the socket, which the service reads as the connection ending. The stack closes the session's CURRENT socket: on a desync the session re-dials internally, so the original writer may no longer be the live one.
async def connect_browser_direct(
    home: Path,
    cdp_port: int,
    *,
    attempts: int = CONNECT_ATTEMPTS,
    delay_s: float = CONNECT_DELAY_S,
    asleep: Callable[[float], Awaitable[None]] = retry_asleep,
) -> tuple[BrowserLineSession, AsyncExitStack]:
    from base.paths import chrome_mcp_socket

    sock = str(chrome_mcp_socket(home, cdp_port))
    reader, writer = await dial_browser_mcp(sock, attempts=attempts, delay_s=delay_s, asleep=asleep)
    session = BrowserLineSession(reader, writer, sock=sock, asleep=asleep)
    stack = AsyncExitStack()
    stack.push_async_callback(session.close)
    return session, stack


async def connect_routed_browser(
    home: Path, cdp_port: int, factory: BrowserFactory
) -> tuple[BrowserSession, AsyncExitStack]:
    stack = AsyncExitStack()
    local: BrowserLineSession | None = None

    async def close_local() -> None:
        nonlocal local
        if local is not None:
            await local.close()
            local = None

    async def request(message: dict[str, object]) -> object:
        nonlocal local
        if local is None:
            try:
                local, _ = await connect_browser_direct(home, cdp_port)
            except ConnectionError:
                raise RuntimeError(
                    "Local Chrome is unavailable. Run `meiva computer list` to select a remote host."
                ) from None
        try:
            return await local._request(message)
        except OSError as error:
            if isinstance(error, ConnectionError) or error.errno in (errno.EPIPE, errno.ECONNRESET):
                await close_local()
            raise

    session = factory(request)
    await session.start()
    stack.push_async_callback(close_local)
    stack.push_async_callback(session.close)
    return session, stack


def _sync_browser_request(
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
        raise MCPConnectError(f"browser-mcp daemon not reachable at {sock_path}: {exc}") from exc
    line = b"".join(chunks).split(b"\n", 1)[0]
    if not line:
        raise MCPConnectError(f"browser-mcp daemon at {sock_path} closed the connection")
    try:
        resp = object_of(json.loads, line)
    except json.JSONDecodeError as exc:
        raise MCPCallError(f"browser-mcp daemon returned invalid JSON: {exc}") from exc
    if not is_object_dict(resp):
        raise MCPCallError("browser-mcp daemon returned a non-object response")
    if resp.get("ok") is False:
        raise MCPCallError(str(resp.get("error", "browser-mcp daemon error")))
    return resp.get("result")


class DirectBrowserClient:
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
        raw = _sync_browser_request(
            self.socket_path, {"method": "list_tools"}, timeout_seconds=timeout_seconds
        )
        if not is_object_list(raw):
            raise MCPCallError("browser-mcp daemon returned a tool list that is not a list")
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
        payload: dict[str, object] = {"method": "call_tool", "tool": tool, "args": dict(args)}
        if effective_agent_id is not None:
            payload["agent_id"] = str(effective_agent_id)
        raw = _sync_browser_request(self.socket_path, payload, timeout_seconds=timeout_seconds)
        if not is_object_dict(raw):
            raise MCPCallError("browser-mcp daemon returned a non-object tool result")
        return raw
