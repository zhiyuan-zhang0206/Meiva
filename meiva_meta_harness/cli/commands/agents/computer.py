# meiva:note
# `meiva computer`: user and agent discovery/control commands for this machine's desktop.
#
# - `meiva computer list [--json]`: the local desktop with its computer-mcp, browser-mcp and
#   screen-lease state.
# - `meiva computer release`: user force-release of all local control leases.

from __future__ import annotations

import json
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue, ValidationError

from base.api_contracts.host.status import ComputerDaemonStatus, ComputerTargetRow
from base.paths import computer_mcp_socket
from meiva_meta_harness.cli.boundary.json_text import loads

_LOCAL_SOCKET_TIMEOUT_S = 2.0


def _format_holder(raw: UUID | None) -> str | None:
    return None if raw is None else f"agent:{raw}"


def format_computer_table(rows: Sequence[ComputerTargetRow]) -> str:
    headers = ("TARGET", "OS", "STATUS", "HELD_BY", "CHROME", "NOTES / CAPABILITIES")
    matrix = [(r.target, r.os, r.status, r.held_by or "-", r.browser_status, r.notes) for r in rows]
    widths = [
        max([len(headers[col]), *(len(row[col]) for row in matrix)]) for col in range(len(headers))
    ]
    lines = [
        "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip(),
        "  ".join("-" * widths[i] for i in range(len(headers))).rstrip(),
    ]
    for row in matrix:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def _daemon_status(sock_path: Path, *, timeout_s: float) -> object:
    """The `result` of a desktop daemon's `status` method, or None when it gives none."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(str(sock_path))
            stream = s.makefile("rwb")
            stream.write((json.dumps({"id": 1, "method": "status"}) + "\n").encode("utf-8"))
            stream.flush()
            line = stream.readline()
    except OSError:
        return None
    if not line:
        return None
    try:
        resp = loads(line)
    except ValueError:
        return None
    if not isinstance(resp, dict) or resp.get("ok") is not True:
        return None
    return resp.get("result")


def browser_daemon_available(sock_path: Path) -> bool:
    return _daemon_status(sock_path, timeout_s=1.0) is True


def _probe_local_daemon_status(home: Path) -> ComputerDaemonStatus | None:
    result = _daemon_status(computer_mcp_socket(home), timeout_s=_LOCAL_SOCKET_TIMEOUT_S)
    if not isinstance(result, dict):
        return None
    try:
        return ComputerDaemonStatus.model_validate(result)
    except ValidationError:
        return None


def _collect_local_rows(
    home: Path,
    platform_system: str,
    local_machine: str | None,
    local_description: str | None,
    *,
    browser_available: bool | None,
) -> list[ComputerTargetRow]:
    local_os = "macos" if platform_system == "darwin" else platform_system
    local_status = _probe_local_daemon_status(home)
    chrome = _browser_status(available=browser_available)
    if local_status is not None and local_status.local_available:
        return [
            ComputerTargetRow(
                target="local",
                os=local_os,
                status="online",
                held_by=_format_holder(local_status.holder),
                browser_status=chrome,
                notes=(local_description or f"local desktop ({local_machine or local_os})").strip(),
            )
        ]
    if (local_status is None and platform_system == "darwin") or browser_available is True:
        return [
            ComputerTargetRow(
                target="local",
                os=local_os,
                status="offline",
                held_by=None,
                browser_status=chrome,
                notes=(local_description or "local desktop (computer-mcp not running)").strip(),
            )
        ]
    return []


def _browser_status(*, available: bool | None) -> str:
    if available is None:
        return "unknown"
    return "online" if available else "offline"


def cmd_computer_list(
    *,
    home: Path,
    platform_system: str,
    local_machine: str | None = None,
    local_description: str | None = None,
    local_browser_available: bool | None = None,
    json_output: bool = False,
) -> int:
    rows = _collect_local_rows(
        home,
        platform_system,
        local_machine,
        local_description,
        browser_available=local_browser_available,
    )
    if json_output:
        print(json.dumps([r.model_dump(mode="json") for r in rows], ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No computer-use targets available. Start computer-mcp.")
        return 0
    print(format_computer_table(rows))
    return 0


# meiva:note
# Release every screen and app lease. `home` is the one the invocation settled
# on; the daemon's socket lives under it.
def cmd_computer_release(*, home: Path) -> int:
    sock_path = str(computer_mcp_socket(home))
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock_path)
    except (FileNotFoundError, ConnectionRefusedError) as e:
        print(f"computer-mcp daemon not reachable at {sock_path}: {e}", file=sys.stderr)
        return 1
    with s:
        stream = s.makefile("rwb")
        req = {
            "id": 1,
            "method": "call_tool",
            "tool": "release_control",
            "args": {"force": True},
        }
        stream.write((json.dumps(req) + "\n").encode())
        stream.flush()
        line = stream.readline()
    if not line:
        print("computer-mcp daemon closed the connection", file=sys.stderr)
        return 1
    try:
        resp = loads(line)
    except ValueError:
        resp = None
    if not isinstance(resp, dict):
        print("computer-mcp daemon returned a corrupted response", file=sys.stderr)
        return 1
    if resp.get("ok") is not True:
        print(f"release failed: {resp.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    result: JsonValue = None
    match resp.get("result"):
        case {"content": [{"text": str(text)}, *_]}:
            try:
                result = loads(text)
            except ValueError:
                result = None
        case _:
            result = None
    return _report_release(result)


def _report_release(result: JsonValue) -> int:
    match result:
        case {"mouse_release_error": str(error)}:
            print(f"mouse not released: {error}", file=sys.stderr)
            return 1
        case {"released": None}:
            print("desktop was free (no holder)")
            return 0
        case {"released": str(holder)}:
            holders: list[JsonValue] = [holder]
        case {"released": [first, *rest]}:
            holders = [first, *rest]
        case _:
            holders = []
    try:
        agents = [str(UUID(uid)) for uid in holders if isinstance(uid, str)]
    except ValueError:
        agents = []
    if not agents or len(agents) != len(holders):
        print("computer-mcp daemon returned an unexpected release payload", file=sys.stderr)
        return 1
    noun = "agent" if len(agents) == 1 else "agents"
    print(f"released desktop control from {noun} {', '.join(agents)}")
    return 0
