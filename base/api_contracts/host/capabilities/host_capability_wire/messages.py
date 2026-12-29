"""Requests and replies on the Host capability socket."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    UUID7,
    Field,
    TypeAdapter,
)

from base.api_contracts.host.capabilities.host_capability_wire import (
    HostCapabilityCall,
    HostCapabilityResult,
    SdkWire,
    omit_none,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.directory import (
    AgentDirectoryRead,
    ReadAgentDirectory,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.peers import (
    HostAgentCall,
    HostAgentResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    ReadSelfTimeline,
    RestartQueued,
    RestartSelf,
    SelfTimelineRead,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendDelivered,
    SendToAgent,
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.model_usage import (
    ModelCallRecorded,
    RecordModelCall,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.questions import (
    AskUser,
    CloseUserQuestion,
    QuestionClosed,
    QuestionsAsked,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.schedules import (
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ScheduleDirectoryRead,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.steps import (
    SetSteps,
    StepsUpdatedResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    CompleteBackgroundShell,
    ListShellSessions,
    ReleaseShellSession,
    RenewShellSession,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    BackgroundShellCompleted,
    ShellSessionAllocated,
    ShellSessionReleased,
    ShellSessionRenewed,
    ShellSessionsListed,
)
from base.api_contracts.runtime.events import AgentAlias


class IdentifyCaller(SdkWire):
    action: Literal["identity"] = "identity"


class CallerIdentity(SdkWire):
    result: Literal["identity"] = "identity"
    agent: UUID7
    workspace: Path
    alias: AgentAlias | None = None


class HostSDKRefusal(SdkWire):
    result: Literal["refused"] = "refused"
    reason: Literal[
        "unauthorized",
        "invalid_request",
        "operation_conflict",
        "unavailable",
        "unknown_alias",
        "cluster_unavailable",
        "alias_unavailable",
        "schedule_not_found",
        "question_not_found",
        "shell_not_found",
        "shell_expired",
        "not_delivered",
    ]
    detail: str | None = Field(default=None, exclude_if=omit_none)


type HostSDKRead = ReadAgentDirectory | ReadScheduleDirectory | ReadScheduleDetails


type HostSDKRequest = (
    IdentifyCaller
    | SendToAgent
    | HostSDKRead
    | SpawnAgent
    | RestartSelf
    | ReadSelfTimeline
    | HostAgentCall
    | AskUser
    | CloseUserQuestion
    | SetSteps
    | AllocateShellSession
    | RenewShellSession
    | ReleaseShellSession
    | ListShellSessions
    | CompleteBackgroundShell
    | RecordModelCall
    | HostCapabilityCall
)


type HostSDKResult = (
    CallerIdentity
    | SendDelivered
    | AgentDirectoryRead
    | ScheduleDirectoryRead
    | SpawnAccepted
    | RestartQueued
    | SelfTimelineRead
    | HostAgentResult
    | QuestionsAsked
    | QuestionClosed
    | StepsUpdatedResult
    | ShellSessionAllocated
    | ShellSessionRenewed
    | ShellSessionReleased
    | ShellSessionsListed
    | BackgroundShellCompleted
    | ModelCallRecorded
    | HostCapabilityResult
)


HOST_SDK_REQUEST: TypeAdapter[HostSDKRequest] = TypeAdapter(
    Annotated[HostSDKRequest, Field(discriminator="action")]
)


HOST_SDK_RESPONSE: TypeAdapter[HostSDKResult | HostSDKRefusal] = TypeAdapter(
    Annotated[HostSDKResult | HostSDKRefusal, Field(discriminator="result")]
)
