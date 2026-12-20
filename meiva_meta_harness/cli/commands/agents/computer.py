# meiva:note
# `meiva computer`: user and agent discovery/control commands for computer-use targets.
#
# - `meiva computer list [--json]`: discovery of `local` and external SSH hosts from
#   `$MEIVA_HOME/remote_hosts.toml` (`ssh://<alias>`), including lightweight health and
#   lease-holder probing with zero secret disclosure.
# - `meiva computer release [--host <target>]`: user force-release of the screen lease on
#   local or a named remote host.

from __future__ import annotations

import json
import socket
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import JsonValue, ValidationError

from base.api_contracts.host.status import (
    ComputerDaemonStatus,
    ComputerTargetRow,
    RemoteBridgeHealth,
)
from base.host.remote_hosts import RemoteHostConfigError, load_remote_hosts
from base.paths import computer_mcp_socket
from meiva_meta_harness.cli.boundary.json_body import loads
from meiva_meta_harness.desktop.remote.win_bridge import probe_win_bridge_health

_LOCAL_SOCKET_TIMEOUT_S = 2.0


def _format_holder(raw: object) -> str | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return f"agent:{raw}"
    return str(raw)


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


def _probe_local_daemon_status(home: Path) -> ComputerDaemonStatus | None:
    sock_path = str(computer_mcp_socket(home))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(_LOCAL_SOCKET_TIMEOUT_S)
            s.connect(sock_path)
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
    result = resp.get("result")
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


def _collect_ssh_rows(
    home: Path,
    ssh_health_probe: Callable[[str], RemoteBridgeHealth | None],
) -> list[ComputerTargetRow]:
    remote_hosts = load_remote_hosts(home=home)
    rows: list[ComputerTargetRow] = []
    for alias in sorted(remote_hosts):
        cfg = remote_hosts[alias]
        status_label = "configured (on-demand ssh)"
        held_by: str | None = None
        if cfg.local_port is not None:
            health = ssh_health_probe(f"http://127.0.0.1:{cfg.local_port}")
            if health is not None and health.ok:
                status_label = "aborted (corner failsafe)" if health.session_aborted else "online"
                held_by = _format_holder(health.lease_holder)
            else:
                status_label = "offline"
        rows.append(
            ComputerTargetRow(
                target=cfg.target_uri,
                os=cfg.os,
                status=status_label,
                held_by=held_by,
                notes=cfg.summary_notes,
                browser_status="unprobed (SSH)",
            )
        )
    return rows


def cmd_computer_list(
    *,
    home: Path,
    platform_system: str,
    local_machine: str | None = None,
    local_description: str | None = None,
    local_browser_available: bool | None = None,
    ssh_health_probe: Callable[[str], RemoteBridgeHealth | None] = probe_win_bridge_health,
    json_output: bool = False,
) -> int:
    rows = _collect_local_rows(
        home,
        platform_system,
        local_machine,
        local_description,
        browser_available=local_browser_available,
    )
    try:
        rows.extend(_collect_ssh_rows(home, ssh_health_probe))
    except RemoteHostConfigError as exc:
        print(f"invalid remote_hosts.toml: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps([r.model_dump(mode="json") for r in rows], ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print(
            "No computer-use targets available. Configure $MEIVA_HOME/remote_hosts.toml or start computer-mcp."
        )
        return 0
    print(format_computer_table(rows))
    return 0


# meiva:note
# Force-release the screen from its current holder. `home` is the one the invocation settled
# on; the daemon's socket lives under it.
def cmd_computer_release(*, home: Path, host: str | None = None) -> int:
    sock_path = str(computer_mcp_socket(home))
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock_path)
    except (FileNotFoundError, ConnectionRefusedError) as e:
        print(f"computer-mcp daemon not reachable at {sock_path}: {e}", file=sys.stderr)
        return 1
    args_payload: dict[str, object] = {"force": True}
    if host:
        args_payload["host"] = host
    with s:
        stream = s.makefile("rwb")
        req = {
            "id": 1,
            "method": "call_tool",
            "tool": "release_control",
            "args": args_payload,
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
    match result:
        case {"released": None, "remote_released": True}:
            print("released the remote screen lease")
            return 0
        case {"released": None}:
            print("screen was free (no holder)")
            return 0
        case {"released": int(released)} if not isinstance(released, bool):
            print(f"released the screen from agent {released}")
            return 0
        case _:
            print("computer-mcp daemon returned an unexpected release payload", file=sys.stderr)
            return 1
