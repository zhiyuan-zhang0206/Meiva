"""Requests and replies on the Host capability socket."""

from typing import Annotated, ClassVar, Literal

from pydantic import (
    UUID7,
    AwareDatetime,
    Field,
)

from base.api_contracts.harness.values import AgentRunStatus
from base.api_contracts.host.agents.agent_roster import (
    AgentDirectoryRow,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_READ_LIMIT,
    SDK_SLOW_TIMEOUT_SECONDS,
    SdkWire,
    omit_none,
)
from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState
from base.api_contracts.runtime.events import AgentAlias, UnavailableHosts


class ReadAgentStatus(SdkWire):
    action: Literal["agent_status"] = "agent_status"
    target: UUID7 | AgentAlias


class ReadAgentLastMessage(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["agent_last_message"] = "agent_last_message"
    target: UUID7 | AgentAlias


class InterruptAgent(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["agent_interrupt"] = "agent_interrupt"
    target: UUID7 | AgentAlias
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None


type HostAgentCall = ReadAgentStatus | ReadAgentLastMessage | InterruptAgent


def _complete(hosts: tuple[str, ...]) -> bool:
    return not hosts


class AgentStatusRead(SdkWire):
    result: Literal["agent_status"] = "agent_status"
    status: AgentRunStatus
    agent: AgentDirectoryRow | None = Field(default=None, exclude_if=omit_none)
    working: bool | None = Field(default=None, exclude_if=omit_none)
    active: bool | None = Field(default=None, exclude_if=omit_none)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=omit_none)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=omit_none)
    unavailable_hosts: UnavailableHosts = Field(default=(), exclude_if=_complete)


class AgentLastMessageRead(SdkWire):
    result: Literal["agent_last_message"] = "agent_last_message"
    text: str | None
    agent: AgentDirectoryRow | None = Field(default=None, exclude_if=omit_none)


class AgentInterruptResult(SdkWire):
    result: Literal["agent_interrupt"] = "agent_interrupt"
    interrupted: bool


type HostAgentResult = AgentStatusRead | AgentLastMessageRead | AgentInterruptResult
