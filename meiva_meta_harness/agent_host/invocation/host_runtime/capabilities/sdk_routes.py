# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent,
# schedule process or detached background-shell completion, answered in the socket's wire
# shape. `HostSDKServer` authenticates the caller and hands its principal here; the `/mcp`
# tools of an external agent reach the same service through `HostExternalMcpBridge`. Both
# transports mount the operation rows of `bindings.py`.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from pydantic import BaseModel

from meiva.support.host_sdk import (
    CompleteBackgroundShell,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SpawnAgent,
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


@dataclass(frozen=True, slots=True)
class _Admission:
    call: Callable[[HostSDKRequest], Awaitable[HostSDKResult | HostSDKRefusal]]
    recheck_active: bool
    require_active: Callable[[], None] | None


def _admit_agent(
    binding: AgentSdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
) -> HostSDKRefusal | _Admission:
    if not isinstance(caller, AgentCaller):
        return HostSDKRefusal(reason="unauthorized")
    if service is None and binding.service_required:
        return HostSDKRefusal(reason=binding.unavailable)
    return _Admission(
        call=partial(binding.call, service, caller),
        recheck_active=binding.recheck_active,
        require_active=caller.require_active,
    )


def _admit(
    binding: SdkBinding,
    service: HostCapabilityService | None,
    caller: SdkCaller,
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
        return _admit_agent(binding, service, caller)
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
    request: HostSDKRequest,
) -> HostSDKResult | HostSDKRefusal:
    binding = _binding_for(request)
    admitted = _admit(binding, service, caller)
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
