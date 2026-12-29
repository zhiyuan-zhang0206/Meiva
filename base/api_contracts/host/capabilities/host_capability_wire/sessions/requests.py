"""Requests and replies on the Host capability socket."""

from typing import Annotated, ClassVar, Literal

from pydantic import (
    UUID7,
    Field,
)

from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_READ_LIMIT,
    SDK_SLOW_TIMEOUT_SECONDS,
    SdkWire,
)

type ShellNotifyPolicy = Literal["always", "on_failure", "never"]


type ShellSessionId = Annotated[int, Field(ge=0, le=2**53 - 1)]


class AllocateShellSession(SdkWire):
    action: Literal["shell_allocate"] = "shell_allocate"
    label: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    cwd: Annotated[str, Field(min_length=1, max_length=4096)]
    ttl_seconds: Annotated[float, Field(gt=0, le=259_200)]
    is_background: bool = False
    notify_policy: ShellNotifyPolicy | None = None
    log_path: Annotated[str, Field(min_length=1, max_length=4096)] | None = None


class RenewShellSession(SdkWire):
    action: Literal["shell_renew"] = "shell_renew"
    session_id: ShellSessionId
    ttl_seconds: Annotated[float, Field(gt=0, le=259_200)]


class ReleaseShellSession(SdkWire):
    action: Literal["shell_release"] = "shell_release"
    session_id: ShellSessionId


class ListShellSessions(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["shell_list"] = "shell_list"


class CompleteBackgroundShell(SdkWire):
    action: Literal["shell_complete_background"] = "shell_complete_background"
    agent: UUID7 | None = None
    session_id: ShellSessionId
    exit_code: Annotated[int, Field(ge=0, le=255)]
    completion_token: Annotated[str, Field(min_length=1, max_length=256)] | None = None
