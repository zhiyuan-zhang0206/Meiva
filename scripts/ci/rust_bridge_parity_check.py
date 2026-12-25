"""Cross-language stdio MCP parity check for `meiva-mcp-bridge` and Python MCP wrappers.

Starts a local Unix-domain mock daemon speaking the browser/computer daemon wire protocol,
drives the target bridge over stdio JSON-RPC 2.0, and validates every response against
`mcp.types.Tool` and `mcp.types.CallToolResult` plus camelCase normalization and `agent_id`
stamping semantics.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from mcp.types import CallToolResult, Tool
from pydantic import TypeAdapter

BridgeKind = Literal["browser", "computer"]
_AGENT_UUID = "01930000-0000-7000-8000-000000000001"
_DICT = TypeAdapter(dict[str, object])
_LIST = TypeAdapter(list[object])
_TIMEOUT_S = 15.0

_MOCK_TOOLS: list[dict[str, object]] = [
    {
        "name": "snake_tool",
        "description": "snake_case keys normalized to camelCase",
        "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
        "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
    },
    {
        "name": "missing_schema_tool",
        "description": "missing inputSchema defaults to object",
        "input_schema": "not-an-object",
    },
    {
        "name": "mixed_schema_tool",
        "description": "existing camelCase wins over snake_case",
        "input_schema": {"type": "object", "title": "snake"},
        "inputSchema": {"type": "object", "title": "camel"},
    },
]

_MOCK_CALL_RESULT: dict[str, object] = {
    "content": [
        {"type": "text", "text": "ok"},
        {
            "type": "resource",
            "resource": {
                "uri": "file:///sample.txt",
                "mime_type": "text/plain",
                "text": "hello",
            },
        },
    ],
    "is_error": False,
    "structured_content": {"ok": True},
}


class _MockDaemon:
    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.requests: list[dict[str, object]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(socket_path))
        self._server.listen(4)
        self._server.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
        self._server.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn = self._server.accept()[0]
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                self._handle_conn(conn)

    def _handle_conn(self, conn: socket.socket) -> None:
        buf = bytearray()
        while not self._stop.is_set():
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while (newline := buf.find(b"\n")) != -1:
                line = bytes(buf[:newline])
                del buf[: newline + 1]
                if not line.strip():
                    continue
                req = _DICT.validate_json(line)
                with self._lock:
                    self.requests.append(req)
                method = req.get("method")
                result: object = _MOCK_TOOLS if method == "list_tools" else _MOCK_CALL_RESULT
                reply = {"id": req.get("id"), "ok": True, "result": result}
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))


def _require(message: str, *, ok: bool) -> None:
    if not ok:
        raise AssertionError(message)


def _child_env(
    kind: BridgeKind,
    socket_path: Path,
    *,
    base_env: dict[str, str],
    agent_id: str | None,
) -> dict[str, str]:
    env = {
        key: value
        for key, value in base_env.items()
        if key
        not in {
            "MEIVA_AGENT_ID",
            "MEIVA_CHROME_MCP_SOCKET",
            "MEIVA_COMPUTER_MCP_SOCKET",
            "MEIVA_HOST_SDK_SOCKET",
            "MEIVA_HOME",
        }
    }
    sock_key = "MEIVA_CHROME_MCP_SOCKET" if kind == "browser" else "MEIVA_COMPUTER_MCP_SOCKET"
    env[sock_key] = str(socket_path)
    if agent_id is not None:
        env["MEIVA_AGENT_ID"] = agent_id
    return env


def _verify_handshake(
    kind: BridgeKind,
    init_reply: dict[str, object],
    ping_reply: dict[str, object],
) -> None:
    expected_server = "chrome" if kind == "browser" else "computer_use"
    init_res = _DICT.validate_python(init_reply["result"])
    _require(
        f"{kind}: bad protocolVersion {init_res}",
        ok=init_res.get("protocolVersion") == "2025-06-18",
    )
    _require(
        f"{kind}: bad capabilities {init_res}",
        ok=init_res.get("capabilities") == {"tools": {"listChanged": False}},
    )
    _require(
        f"{kind}: bad serverInfo {init_res}",
        ok=init_res.get("serverInfo") == {"name": expected_server, "version": "1.0.0"},
    )
    _require(
        f"{kind}: ping reply id/result mismatch {ping_reply}",
        ok=ping_reply.get("id") == 2 and ping_reply.get("result") == {},
    )


def _verify_tools_list(kind: BridgeKind, reply: dict[str, object]) -> None:
    list_res = _DICT.validate_python(reply["result"])
    tools_raw = _LIST.validate_python(list_res["tools"])
    _require(f"{kind}: expected 3 tools, got {len(tools_raw)}", ok=len(tools_raw) == 3)
    validated_tools = [Tool.model_validate(item) for item in tools_raw]
    raw_by_name = {
        str(tool["name"]): tool for tool in (_DICT.validate_python(item) for item in tools_raw)
    }
    snake_tool = raw_by_name["snake_tool"]
    _require(
        f"{kind}: snake_case tool keys leaked {snake_tool}",
        ok="input_schema" not in snake_tool
        and "output_schema" not in snake_tool
        and "inputSchema" in snake_tool
        and "outputSchema" in snake_tool,
    )
    _require(
        f"{kind}: missing inputSchema not defaulted {raw_by_name['missing_schema_tool']}",
        ok=raw_by_name["missing_schema_tool"].get("inputSchema") == {"type": "object"},
    )
    mixed_schema = _DICT.validate_python(raw_by_name["mixed_schema_tool"]["inputSchema"])
    _require(
        f"{kind}: camelCase inputSchema overwritten {mixed_schema}",
        ok=mixed_schema.get("title") == "camel",
    )
    _require(
        f"{kind}: tool names mismatch",
        ok=[t.name for t in validated_tools]
        == ["snake_tool", "missing_schema_tool", "mixed_schema_tool"],
    )


def _verify_tool_call(kind: BridgeKind, reply: dict[str, object]) -> None:
    call_raw = _DICT.validate_python(reply["result"])
    _require(
        f"{kind}: snake_case call keys leaked {call_raw}",
        ok="is_error" not in call_raw
        and "structured_content" not in call_raw
        and call_raw.get("isError") is False
        and call_raw.get("structuredContent") == {"ok": True},
    )
    content = _LIST.validate_python(call_raw["content"])
    resource = _DICT.validate_python(_DICT.validate_python(content[1])["resource"])
    _require(
        f"{kind}: resource mimeType not normalized {resource}",
        ok="mime_type" not in resource and resource.get("mimeType") == "text/plain",
    )
    parsed_call = CallToolResult.model_validate(call_raw)
    _require(f"{kind}: CallToolResult is_error mismatch", ok=parsed_call.is_error is False)


def _verify_daemon_requests(
    kind: BridgeKind,
    requests: list[dict[str, object]],
    *,
    expected_agent_id: str | None,
) -> None:
    _require(
        f"{kind}: expected 2 daemon requests, got {len(requests)}: {requests}",
        ok=len(requests) == 2,
    )
    for req in requests:
        if expected_agent_id is not None:
            _require(
                f"{kind}: expected agent_id={expected_agent_id}, got {req}",
                ok=req.get("agent_id") == expected_agent_id,
            )
        elif kind == "browser":
            _require(
                f"browser: unset MEIVA_AGENT_ID must omit agent_id, got {req}",
                ok="agent_id" not in req,
            )
        else:
            _require(
                f"computer: unset MEIVA_AGENT_ID must stamp agent_id=null, got {req}",
                ok="agent_id" in req and req["agent_id"] is None,
            )


def verify_responses(
    kind: BridgeKind,
    replies: list[dict[str, object]],
    requests: list[dict[str, object]],
    *,
    expected_agent_id: str | None,
) -> None:
    _require(f"{kind}: expected 4 replies, got {len(replies)}: {replies}", ok=len(replies) == 4)
    _verify_handshake(kind, replies[0], replies[1])
    _verify_tools_list(kind, replies[2])
    _verify_tool_call(kind, replies[3])
    _verify_daemon_requests(kind, requests, expected_agent_id=expected_agent_id)


def _run_case(
    command: list[str],
    kind: BridgeKind,
    *,
    base_env: dict[str, str],
    agent_id: str | None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="mrb-") as td:
        sock = Path(td) / "d.sock"
        daemon = _MockDaemon(sock)
        daemon.start()
        try:
            payload = "\n".join(
                json.dumps(msg)
                for msg in (
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-06-18"},
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "snake_tool", "arguments": {"x": 1}},
                    },
                )
            )
            env = _child_env(kind, sock, base_env=base_env, agent_id=agent_id)
            proc = subprocess.run(  # noqa: S603 - explicit bridge command under test
                command,
                input=payload + "\n",
                env=env,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_S,
                check=False,
            )
            _require(
                f"{kind}: bridge exited {proc.returncode} (stderr={proc.stderr!r})",
                ok=proc.returncode == 0,
            )
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            replies = [_DICT.validate_json(line) for line in lines]
            verify_responses(kind, replies, daemon.requests, expected_agent_id=agent_id)
        finally:
            daemon.close()


def verify_command(command_for: Callable[[BridgeKind], list[str]], env: dict[str, str]) -> None:
    """Run browser (unset and UUIDv7 agent_id) and computer (unset agent_id) parity cases."""
    _run_case(command_for("browser"), "browser", base_env=env, agent_id=None)
    _run_case(command_for("browser"), "browser", base_env=env, agent_id=_AGENT_UUID)
    _run_case(command_for("computer"), "computer", base_env=env, agent_id=None)


def _wrapper_command(kind: BridgeKind, *, python: str) -> list[str]:
    if kind == "browser":
        return [python, "-m", "meiva_meta_harness.desktop.browser.mcp_wrapper"]
    return [python, "-m", "meiva_meta_harness.desktop.computer.mcp_wrapper"]


def main(argv: list[str], environ: dict[str, str]) -> int:
    parser = argparse.ArgumentParser(description="Verify MCP bridge wire parity")
    target = parser.add_mutually_exclusive_group(required=True)
    _ = target.add_argument("--binary", type=Path, help="Path to compiled meiva-mcp-bridge binary")
    _ = target.add_argument(
        "--python-wrappers",
        action="store_true",
        help="Verify against the Python browser/computer mcp_wrapper modules",
    )
    ns = vars(parser.parse_args(argv))
    if ns.get("python_wrappers") is True:
        python = sys.executable
        verify_command(lambda kind: _wrapper_command(kind, python=python), environ)
    else:
        raw_binary = ns.get("binary")
        if not isinstance(raw_binary, Path):
            raise AssertionError("missing --binary path")
        binary = raw_binary
        _require(f"bridge binary not found: {binary}", ok=binary.is_file())
        verify_command(lambda kind: [str(binary), "--kind", kind], environ)
    _ = sys.stdout.write("rust_bridge_parity_check: all browser/computer MCP checks passed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
