"""Requests and replies on the Host capability socket."""

from typing import ClassVar, Literal

from pydantic import (
    Field,
)

from base.api_contracts.host.agents.agent_roster import (
    DEFAULT_DIRECTORY_LIMIT,
    AgentDirectoryPage,
    DirectoryCursor,
    DirectoryLimit,
    DirectorySearch,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_READ_LIMIT,
    SDK_SLOW_TIMEOUT_SECONDS,
    SdkWire,
    omit_none,
)


class ReadAgentDirectory(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_agents"] = "read_agents"
    display_to_user: bool | None = None
    query: DirectorySearch = ""
    cursor: DirectoryCursor | None = None
    limit: DirectoryLimit = DEFAULT_DIRECTORY_LIMIT


class AgentDirectoryRead(AgentDirectoryPage[int | None]):
    result: Literal["agent_directory"] = "agent_directory"
    total: int | None = Field(default=None, exclude_if=omit_none)
