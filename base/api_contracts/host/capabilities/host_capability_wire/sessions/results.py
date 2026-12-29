"""Requests and replies on the Host capability socket."""

from pathlib import Path
from typing import Literal

from pydantic import (
    AwareDatetime,
)

from base.api_contracts.host.capabilities.host_capability_wire import (
    SdkWire,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    ShellNotifyPolicy,
)


class ShellSessionRow(SdkWire):
    session_id: int
    pty_name: str
    label: str | None
    cwd: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    is_background: bool
    notify_policy: ShellNotifyPolicy | None = None
    log_path: str | None = None


class ShellSessionAllocated(SdkWire):
    result: Literal["shell_allocated"] = "shell_allocated"
    session_id: int
    pty_name: str
    pty_socket: Path
    expires_at: AwareDatetime
    completion_token: str | None = None
    log_path: str | None = None


class ShellSessionRenewed(SdkWire):
    result: Literal["shell_renewed"] = "shell_renewed"
    previous_expires_at: AwareDatetime
    expires_at: AwareDatetime


class ShellSessionReleased(SdkWire):
    result: Literal["shell_released"] = "shell_released"


class ShellSessionsListed(SdkWire):
    result: Literal["shell_listed"] = "shell_listed"
    sessions: tuple[ShellSessionRow, ...]
    pty_socket: Path


class BackgroundShellCompleted(SdkWire):
    result: Literal["shell_background_completed"] = "shell_background_completed"
    delivered: bool
