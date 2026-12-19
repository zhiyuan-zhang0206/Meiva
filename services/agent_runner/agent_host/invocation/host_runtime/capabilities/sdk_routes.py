# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent or
# schedule process the host runs, answered in the socket's wire shape. `HostSDKServer`
# authenticates the caller and hands its principal here; the `/mcp` tools of an external agent
# reach the same service through `HostExternalMcpBridge`. Both transports mount the operation
# rows of `bindings.py`.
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
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    InterruptAgent,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    SendToAgent,
    SpawnAgent,
)

from .bindings import (
    OPERATIONS,
    AgentCaller,
    OperationBinding,
    ScheduleProcessCaller,
    ScheduleSdkBinding,
    SdkBinding,
    SdkCaller,
)
from .service import HostCapabilityService

type CapabilitySDKRequest = (
    HostCapabilityCall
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
    caller: SdkCaller
    call: Callable[[HostSDKRequest], Awaitable[HostSDKResult | HostSDKRefusal]]
    recheck_active: bool


def _admit(
    binding: SdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
    request: HostSDKRequest,
) -> HostSDKRefusal | _Admission:
    if isinstance(binding, ScheduleSdkBinding):
        if not isinstance(caller, ScheduleProcessCaller):
            return HostSDKRefusal(reason="unauthorized")
        if service is None:
            return HostSDKRefusal(reason=binding.unavailable)
        return _Admission(
            caller=caller,
            call=partial(binding.call, service, caller),
            recheck_active=binding.recheck_active,
        )

    def admit(agent: AgentCaller, active_service: HostCapabilityService) -> _Admission:
        return _Admission(
            caller=agent,
            call=partial(binding.call, active_service, agent),
            recheck_active=binding.recheck_active,
        )

    if not isinstance(caller, AgentCaller):
        if binding.grant_before_service:
            return HostSDKRefusal(reason="unauthorized")
        if service is None:
            return HostSDKRefusal(reason=binding.unavailable)
        return HostSDKRefusal(reason="unauthorized")
    grant = binding.grant(request)
    denied = grant is not None and not caller.allowed(grant)
    if binding.grant_before_service:
        if denied:
            return HostSDKRefusal(reason="unauthorized")
        if service is None:
            return HostSDKRefusal(reason=binding.unavailable)
        return admit(caller, service)
    if service is None:
        return HostSDKRefusal(reason=binding.unavailable)
    if denied:
        return HostSDKRefusal(reason="unauthorized")
    return admit(caller, service)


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
    if not isinstance(request, SpawnAgent):
        await asyncio.to_thread(admitted.caller.require_active)
    result = await admitted.call(request)
    if admitted.recheck_active:
        await asyncio.to_thread(admitted.caller.require_active)
    return result
