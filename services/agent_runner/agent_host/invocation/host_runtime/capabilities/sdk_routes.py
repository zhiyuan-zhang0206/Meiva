# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent,
# schedule process or detached background-shell completion, answered in the socket's wire
# shape. `HostSDKServer` authenticates the caller and hands its principal here; the `/mcp`
# tools of an external agent reach the same service through `HostExternalMcpBridge`. Both
# transports mount the operation rows of `bindings.py`.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from pydantic import BaseModel
from typing_extensions import TypeIs

from base.agents.incarnation.host_capability_wire import HostCapabilityCall
from base.agents.incarnation.host_sdk import (
    AllocateShellSession,
    AskUser,
    CloseUserQuestion,
    CompleteBackgroundShell,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    IdentifyCaller,
    InterruptAgent,
    ListShellSessions,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ReadSelfTimeline,
    ReleaseShellSession,
    RenewShellSession,
    RestartSelf,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)

from .bindings import OPERATIONS
from .callers import AgentCaller, DetachedShellCaller, ScheduleProcessCaller
from .operator.table import AgentSdkBinding, OperationBinding, SdkBinding, ShellCompletionSdkBinding
from .service import HostCapabilityService

type SdkCaller = AgentCaller | ScheduleProcessCaller | DetachedShellCaller

type CapabilitySDKRequest = (
    HostCapabilityCall
    | IdentifyCaller
    | RestartSelf
    | ReadSelfTimeline
    | AllocateShellSession
    | RenewShellSession
    | ReleaseShellSession
    | ListShellSessions
    | CompleteBackgroundShell
    | AskUser
    | CloseUserQuestion
    | SetSteps
    | ReadAgentDirectory
    | ReadAgentLastMessage
    | ReadAgentStatus
    | InterruptAgent
    | ReadScheduleDirectory
    | ReadScheduleDetails
    | SendToAgent
    | SpawnAgent
)

SDK_BINDINGS: dict[type[BaseModel], OperationBinding] = {
    operation.sdk.request: operation for operation in OPERATIONS if operation.sdk is not None
}


def is_capability_request(request: HostSDKRequest) -> TypeIs[CapabilitySDKRequest]:
    return type(request) in SDK_BINDINGS


def _binding_for(request: HostSDKRequest) -> SdkBinding:
    operation = SDK_BINDINGS.get(type(request))
    if operation is None or operation.sdk is None:
        raise ValueError(f"{type(request).__name__} is not a capability request")
    return operation.sdk


@dataclass(frozen=True, slots=True)
class _Admission:
    call: Callable[[HostSDKRequest], Awaitable[HostSDKResult | HostSDKRefusal]]
    recheck_active: bool
    require_active: Callable[[], None] | None


def _grant_allowed(caller: AgentCaller, grant: str | tuple[str, ...] | None) -> bool:
    if grant is None:
        return True
    if isinstance(grant, str):
        return caller.allowed(grant)
    return all(caller.allowed(name) for name in grant)


def _agent_admission(
    binding: AgentSdkBinding,
    service: HostCapabilityService | None,
    caller: AgentCaller,
) -> _Admission:
    return _Admission(
        call=partial(binding.call, service, caller),
        recheck_active=binding.recheck_active,
        require_active=caller.require_active,
    )


def _admit_agent(
    binding: AgentSdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
    request: HostSDKRequest,
) -> HostSDKRefusal | _Admission:
    if not isinstance(caller, AgentCaller):
        if binding.grant_before_service or service is not None:
            return HostSDKRefusal(reason="unauthorized")
        return HostSDKRefusal(reason=binding.unavailable)
    denied = not _grant_allowed(caller, binding.grant(request))
    if binding.grant_before_service:
        if denied:
            return HostSDKRefusal(reason="unauthorized")
        if service is None and binding.service_required:
            return HostSDKRefusal(reason=binding.unavailable)
        return _agent_admission(binding, service, caller)
    if service is None and binding.service_required:
        return HostSDKRefusal(reason=binding.unavailable)
    if denied:
        return HostSDKRefusal(reason="unauthorized")
    return _agent_admission(binding, service, caller)


def _admit(
    binding: SdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
    request: HostSDKRequest,
) -> HostSDKRefusal | _Admission:
    if isinstance(binding, ShellCompletionSdkBinding):
        if not isinstance(caller, (AgentCaller, DetachedShellCaller)):
            return HostSDKRefusal(reason="unauthorized")
        if service is None:
            return HostSDKRefusal(reason="unavailable")

        async def call(raw: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
            if not isinstance(raw, CompleteBackgroundShell):
                raise TypeError(
                    f"SDK request {type(raw).__name__} is not {binding.request.__name__}"
                )
            return await binding.call(service, caller, raw)

        return _Admission(
            call=call,
            recheck_active=False,
            require_active=caller.require_active if isinstance(caller, AgentCaller) else None,
        )
    if isinstance(binding, AgentSdkBinding):
        return _admit_agent(binding, service, caller, request)
    if not isinstance(caller, ScheduleProcessCaller):
        return HostSDKRefusal(reason="unauthorized")
    if service is None:
        return HostSDKRefusal(reason=binding.unavailable)
    return _Admission(
        call=partial(binding.call, service, caller),
        recheck_active=binding.recheck_active,
        require_active=caller.require_active,
    )


async def dispatch(
    service: HostCapabilityService | None,
    caller: SdkCaller,
    request: CapabilitySDKRequest,
) -> HostSDKResult | HostSDKRefusal:
    binding = _binding_for(request)
    admitted = _admit(binding, service, caller, request)
    if isinstance(admitted, HostSDKRefusal):
        return admitted
    # `spawn_agent` checks the caller inside its birth scope, preserving its
    # `unauthorized` refusal for a handed-off caller.
    if admitted.require_active is not None and not isinstance(request, SpawnAgent):
        await asyncio.to_thread(admitted.require_active)
    result = await admitted.call(request)
    if admitted.recheck_active and admitted.require_active is not None:
        await asyncio.to_thread(admitted.require_active)
    return result
