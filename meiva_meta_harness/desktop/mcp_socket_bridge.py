# meiva:link meiva_meta_harness/desktop/browser/docs/operations.md
#
# Kept strictly stdlib-only (no mcp, pydantic, or base.host.net imports) so every
# per-agent stdio wrapper stays lightweight in RSS.

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import BinaryIO

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

LINE_LIMIT = 64 * 1024 * 1024

# meiva:note
# How long a desktop MCP bridge or route waits for its daemon to answer one call (seconds).
CONNECT_TIMEOUT_S = 60.0
_TRANSPORT_ERRNOS = frozenset({32, 54, 61})

_HANDSHAKE_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)
_LATEST_HANDSHAKE_VERSION = _HANDSHAKE_PROTOCOL_VERSIONS[-1]

_JSONRPC_PARSE_ERROR = -32700
_JSONRPC_INVALID_REQUEST = -32600
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_INVALID_PARAMS = -32602
_JSONRPC_INTERNAL_ERROR = -32603

_TOOL_KEY_ALIASES: dict[str, str] = {
    "input_schema": "inputSchema",
    "output_schema": "outputSchema",
}
_CALL_RESULT_KEY_ALIASES: dict[str, str] = {
    "is_error": "isError",
    "structured_content": "structuredContent",
}
_CONTENT_BLOCK_KEY_ALIASES: dict[str, str] = {
    "mime_type": "mimeType",
}


class NotDeliveredError(Exception):
    """No byte of the request left, so it is safe to send it again on a new connection."""


def is_transport_error(exc: BaseException) -> bool:
    if type(exc).__name__ in (
        "ConnectionError",
        "BrokenPipeError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "TimeoutError",
    ):
        return True
    return isinstance(exc, OSError) and getattr(exc, "errno", None) in _TRANSPORT_ERRNOS


def _rename_keys(obj: dict[str, object], aliases: Mapping[str, str]) -> dict[str, object]:
    normalized = dict(obj)
    for snake, camel in aliases.items():
        if snake in normalized:
            value = normalized.pop(snake)
            _ = normalized.setdefault(camel, value)
    return normalized


def _normalize_tool(tool: dict[str, object]) -> dict[str, object]:
    normalized = _rename_keys(tool, _TOOL_KEY_ALIASES)
    if not is_object_dict(normalized.get("inputSchema")):
        normalized["inputSchema"] = {"type": "object"}
    return normalized


def _normalize_content_block(block: object) -> object:
    if not is_object_dict(block):
        return block
    normalized = _rename_keys(block, _CONTENT_BLOCK_KEY_ALIASES)
    resource = normalized.get("resource")
    if is_object_dict(resource):
        normalized["resource"] = _rename_keys(resource, _CONTENT_BLOCK_KEY_ALIASES)
    return normalized


def _normalize_tool_result(result: dict[str, object]) -> dict[str, object]:
    normalized = _rename_keys(result, _CALL_RESULT_KEY_ALIASES)
    content = normalized.get("content")
    if is_object_list(content):
        normalized["content"] = [_normalize_content_block(block) for block in content]
    return normalized


def _decode_response_object(line: bytes) -> dict[str, object]:
    decoded = object_of(json.loads, line)
    if not is_object_dict(decoded):
        raise ValueError("expected a JSON object")
    return decoded


async def dial_unix_socket(
    sock: str,
    *,
    service_label: str,
    line_limit: int = LINE_LIMIT,
    attempts: int = 10,
    delay: float = 0.5,
    asleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    last: OSError | None = None
    for attempt in range(attempts):
        try:
            return await asyncio.open_unix_connection(path=sock, limit=line_limit)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            last = exc
        if attempt + 1 < attempts:
            await asleep(delay)
    raise ConnectionError(f"{service_label} not reachable at {sock}: {last}")


class SocketLink:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        service_label: str,
        timeout_reader: Callable[[], float],
        extra_fields: Mapping[str, object],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._service_label = service_label
        self._timeout_reader = timeout_reader
        self._extra_fields = extra_fields
        self._lock = asyncio.Lock()
        self._id = 0
        self._in_step = True

    @property
    def in_step(self) -> bool:
        """Whether every request sent has had its answer.

        If not, the answer may still arrive, and the next request would read it as its own.
        """
        return self._in_step

    async def request(self, payload: dict[str, object]) -> object:
        async with self._lock:
            self._id += 1
            request = {"id": self._id, **payload, **self._extra_fields}
            encoded = (json.dumps(request, ensure_ascii=False) + "\n").encode()

            async def roundtrip() -> object:
                if self._writer.is_closing():
                    raise NotDeliveredError("socket closed before write")
                self._in_step = False
                self._writer.write(encoded)
                # meiva:note
                # asyncio sends at once inside write(), and closes the transport there only when
                # that first send failed: the daemon restarted while this link was idle. After a
                # partial send the transport is still open here, and a later failure is not retried.
                if self._writer.is_closing():
                    raise NotDeliveredError("socket closed before the first byte was sent")
                await self._writer.drain()

                line = await self._reader.readline()
                if not line:
                    raise ConnectionError(f"{self._service_label} closed the connection")
                resp = _decode_response_object(line)
                if resp.get("id") != self._id:
                    raise RuntimeError(
                        f"{self._service_label} response id {resp.get('id')} != request {self._id}"
                    )
                self._in_step = True
                if resp.get("ok") is not True:
                    raise RuntimeError(resp.get("error", f"{self._service_label} error"))
                return resp.get("result")

            return await asyncio.wait_for(roundtrip(), timeout=self._timeout_reader())

    def close(self) -> None:
        with suppress(OSError):
            self._writer.close()


class ReconnectingLink:
    def __init__(
        self,
        connect: Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]],
        link_factory: Callable[[asyncio.StreamReader, asyncio.StreamWriter], SocketLink],
        *,
        max_attempts: int,
        base_delay: float,
        rejection_message: str | None = None,
        close_on_error: Callable[[Exception], bool],
        asleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._connect = connect
        self._link_factory = link_factory
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._rejection_message = rejection_message
        self._close_on_error = close_on_error
        self._asleep = asleep
        self._link: SocketLink | None = None
        self._lock = asyncio.Lock()

    def close(self) -> None:
        if self._link is not None:
            self._drop_link()

    async def _connect_once(self) -> SocketLink:
        reader, writer = await self._connect()
        return self._link_factory(reader, writer)

    def _is_retryable_rejection(self, exc: Exception) -> bool:
        return (
            self._rejection_message is not None
            and isinstance(exc, RuntimeError)
            and self._rejection_message in str(exc)
        )

    def _drop_link(self) -> None:
        if self._link is None:
            raise RuntimeError("no connection to close")
        self._link.close()
        self._link = None

    async def request(self, payload: dict[str, object]) -> object:
        async with self._lock:
            for attempt in range(self._max_attempts):
                if self._link is None:
                    try:
                        self._link = await self._connect_once()
                    except Exception:
                        if attempt + 1 >= self._max_attempts:
                            raise
                        await self._asleep(self._base_delay * (1 << attempt))
                        continue
                link = self._link
                try:
                    return await link.request(payload)
                except NotDeliveredError:
                    self._drop_link()
                    if attempt + 1 >= self._max_attempts:
                        raise
                    await self._asleep(self._base_delay * (1 << attempt))
                except Exception as exc:
                    if self._is_retryable_rejection(exc):
                        self._drop_link()
                        if attempt + 1 >= self._max_attempts:
                            raise
                        await self._asleep(self._base_delay * (1 << attempt))
                        continue
                    if not link.in_step or self._close_on_error(exc):
                        self._drop_link()
                    raise
                except BaseException:
                    # A cancelled call: its answer may still come.
                    if not link.in_step:
                        self._drop_link()
                    raise
            raise RuntimeError("ReconnectingLink exhausted attempts without raising")


def _jsonrpc_result(req_id: object, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _is_valid_id(value: object) -> bool:
    return value is None or (isinstance(value, (str, int)) and not isinstance(value, bool))


def _negotiate_protocol(params: object) -> str:
    if is_object_dict(params):
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in _HANDSHAKE_PROTOCOL_VERSIONS:
            return requested
    return _LATEST_HANDSHAKE_VERSION


async def _handle_tools_list(
    req_id: object, *, server_name: str, link: ReconnectingLink
) -> dict[str, object]:
    try:
        tools = await link.request({"method": "list_tools"})
    except Exception as exc:
        return _jsonrpc_error(req_id, _JSONRPC_INTERNAL_ERROR, str(exc))
    if not is_object_list(tools):
        return _jsonrpc_error(
            req_id,
            _JSONRPC_INTERNAL_ERROR,
            f"the {server_name} daemon answered list_tools with something other than a list",
        )
    normalized_tools: list[dict[str, object]] = []
    for tool in tools:
        if not is_object_dict(tool):
            return _jsonrpc_error(
                req_id,
                _JSONRPC_INTERNAL_ERROR,
                f"the {server_name} daemon answered list_tools with something other than a list",
            )
        normalized_tools.append(_normalize_tool(tool))
    return _jsonrpc_result(req_id, {"tools": normalized_tools})


async def _handle_tools_call(
    req_id: object, params: object, *, server_name: str, link: ReconnectingLink
) -> dict[str, object]:
    if not is_object_dict(params):
        return _jsonrpc_error(req_id, _JSONRPC_INVALID_PARAMS, "Invalid params: expected object")
    tool_name = params.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return _jsonrpc_error(req_id, _JSONRPC_INVALID_PARAMS, "Invalid params: missing tool name")
    raw_args = params.get("arguments")
    if raw_args is None:
        args: dict[str, object] = {}
    elif is_object_dict(raw_args):
        args = raw_args
    else:
        return _jsonrpc_error(
            req_id, _JSONRPC_INVALID_PARAMS, "Invalid params: arguments must be an object"
        )
    try:
        result = await link.request({"method": "call_tool", "tool": tool_name, "args": args})
    except Exception as exc:
        return _jsonrpc_error(req_id, _JSONRPC_INTERNAL_ERROR, str(exc))
    if not is_object_dict(result):
        return _jsonrpc_error(
            req_id,
            _JSONRPC_INTERNAL_ERROR,
            f"the {server_name} daemon answered call_tool with something other than an object",
        )
    return _jsonrpc_result(req_id, _normalize_tool_result(result))


async def handle_jsonrpc_line(
    raw_line: bytes,
    *,
    server_name: str,
    link: ReconnectingLink,
) -> dict[str, object] | None:
    """Handle one newline-delimited MCP JSON-RPC message; return None for notifications."""
    try:
        parsed = object_of(json.loads, raw_line)
    except (ValueError, UnicodeDecodeError) as exc:
        return _jsonrpc_error(None, _JSONRPC_PARSE_ERROR, f"Parse error: {exc}")

    if not is_object_dict(parsed):
        return _jsonrpc_error(None, _JSONRPC_INVALID_REQUEST, "Invalid Request: expected object")
    if "id" not in parsed:
        return None
    req_id = parsed["id"]
    if not _is_valid_id(req_id):
        return _jsonrpc_error(None, _JSONRPC_INVALID_REQUEST, "Invalid Request: bad id")
    method = parsed.get("method")
    if not isinstance(method, str):
        return _jsonrpc_error(req_id, _JSONRPC_INVALID_REQUEST, "Invalid Request: missing method")

    params = parsed.get("params")
    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": _negotiate_protocol(params),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": "1.0.0"},
            },
        )
    if method == "ping":
        return _jsonrpc_result(req_id, {})
    if method == "tools/list":
        return await _handle_tools_list(req_id, server_name=server_name, link=link)
    if method == "tools/call":
        return await _handle_tools_call(req_id, params, server_name=server_name, link=link)
    return _jsonrpc_error(req_id, _JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")


async def serve_stdio(
    server_name: str,
    link: ReconnectingLink,
    *,
    stdin: BinaryIO,
    stdout: BinaryIO,
) -> None:
    """Run a thin newline-delimited MCP JSON-RPC stdio server backed by `link`."""
    try:
        while True:
            raw_line = await asyncio.to_thread(stdin.readline)
            if not raw_line:
                break
            if not raw_line.strip():
                continue
            reply = await handle_jsonrpc_line(raw_line, server_name=server_name, link=link)
            if reply is None:
                continue
            # meiva:note
            # JSON may carry half of an emoji (a lone `\ud83d`), which UTF-8 cannot. It becomes "?",
            # because strict clients refuse the whole line over such an escape.
            encoded = (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            try:
                _ = stdout.write(encoded)
                stdout.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        link.close()
