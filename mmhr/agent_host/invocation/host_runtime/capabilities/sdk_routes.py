# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent,
# schedule process or detached background-shell completion, answered in the socket's wire
# shape. `HostSDKServer` authenticates the caller and hands its principal here; the `/mcp`
# tools of an external agent reach the same service through `HostExternalMcpBridge`. Both
# transports mount the operation rows of `bindings.py`.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial

from pydantic import BaseModel

from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    CompleteBackgroundShell,
)

from .bindings import OPERATIONS
from .callers import AgentCaller, DetachedShellCaller, ScheduleProcessCaller
from .service import HostCapabilityService
from .user.table import AgentSdkBinding, OperationBinding, SdkBinding, ShellCompletionSdkBinding

type SdkCaller = AgentCaller | ScheduleProcessCaller | DetachedShellCaller

SDK_BINDINGS: dict[type[BaseModel], OperationBinding] = {
    operation.sdk.request: operation for operation in OPERATIONS if operation.sdk is not None
}


def is_capability_request(request: HostSDKRequest) -> bool:
    return type(request) in SDK_BINDINGS


def _binding_for(request: HostSDKRequest) -> SdkBinding:
    operation = SDK_BINDINGS.get(type(request))
    if operation is None or operation.sdk is None:
        raise ValueError(f"{type(request).__name__} is not a capability request")
    return operation.sdk


type _Call = Callable[[HostSDKRequest], Awaitable[HostSDKResult | HostSDKRefusal]]


def _admit_agent(
    binding: AgentSdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
) -> HostSDKRefusal | _Call:
    if not isinstance(caller, AgentCaller):
        return HostSDKRefusal(reason="unauthorized")
    if service is None and binding.service_required:
        return HostSDKRefusal(reason=binding.unavailable)
    return partial(binding.call, service, caller)


def _admit(
    binding: SdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
) -> HostSDKRefusal | _Call:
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

        return call
    if isinstance(binding, AgentSdkBinding):
        return _admit_agent(binding, service, caller)
    if not isinstance(caller, ScheduleProcessCaller):
        return HostSDKRefusal(reason="unauthorized")
    if service is None:
        return HostSDKRefusal(reason=binding.unavailable)
    return partial(binding.call, service, caller)


async def dispatch(
    service: HostCapabilityService | None,
    caller: SdkCaller,
    request: HostSDKRequest,
) -> HostSDKResult | HostSDKRefusal:
    binding = _binding_for(request)
    admitted = _admit(binding, service, caller)
    if isinstance(admitted, HostSDKRefusal):
        return admitted
    return await admitted(request)
