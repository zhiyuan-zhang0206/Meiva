# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent the
# host runs, answered in the socket's wire shape. `HostSDKServer` authenticates the caller and
# checks its SDK grants (`sdk_name`) before it hands the request here; the `/mcp` tools of an
# external agent reach the same service through `HostExternalMcpBridge`. Both transports mount
# the operation rows of `bindings.py`.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel
from typing_extensions import TypeIs

from base.agents.incarnation.host_capability_wire import HostCapabilityCall
from base.agents.incarnation.host_sdk import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    ReadAgentDirectory,
    ReadScheduleDetails,
    ReadScheduleDirectory,
)

from .bindings import OPERATIONS, SdkBinding
from .service import HostCapabilityService

type CapabilitySDKRequest = (
    HostCapabilityCall | ReadAgentDirectory | ReadScheduleDirectory | ReadScheduleDetails
)

_BINDINGS: dict[type[BaseModel], SdkBinding] = {
    operation.sdk.request: operation.sdk for operation in OPERATIONS if operation.sdk is not None
}


def is_capability_request(request: HostSDKRequest) -> TypeIs[CapabilitySDKRequest]:
    return type(request) in _BINDINGS


def _binding_for(request: HostSDKRequest) -> SdkBinding:
    binding = _BINDINGS.get(type(request))
    if binding is None:
        raise ValueError(f"{type(request).__name__} is not a capability request")
    return binding


# meiva:note
# The `meiva.*` member a request acts as, the name an agent's `sdk_disable` turns it off by.
# The birth-chain read is framework context, not an SDK member, so no grant covers it.
def sdk_name(request: HostSDKRequest) -> str | None:
    binding = _binding_for(request)
    return binding.grant(request)


@dataclass(frozen=True, slots=True)
class _Admission:
    service: HostCapabilityService
    agent: UUID | None
    require_active: Callable[[], None]


def _denied(grant: str | None, allowed: Callable[[str], bool] | None) -> bool:
    return allowed is None or (grant is not None and not allowed(grant))


def _admit(
    binding: SdkBinding,
    service: HostCapabilityService | None,
    agent: UUID | None,
    grant: str | None,
    allowed: Callable[[str], bool] | None,
    require_active: Callable[[], None] | None,
) -> HostSDKRefusal | _Admission:
    if binding.grant_before_service:
        if _denied(grant, allowed) or require_active is None:
            return HostSDKRefusal(reason="unauthorized")
        if service is None:
            return HostSDKRefusal(reason=binding.unavailable)
        if binding.needs_agent and agent is None:
            return HostSDKRefusal(reason="unauthorized")
        return _Admission(service=service, agent=agent, require_active=require_active)
    if service is None:
        return HostSDKRefusal(reason=binding.unavailable)
    if agent is None or require_active is None or _denied(grant, allowed):
        return HostSDKRefusal(reason="unauthorized")
    return _Admission(service=service, agent=agent, require_active=require_active)


async def dispatch(
    service: HostCapabilityService | None,
    agent: UUID | None,
    request: CapabilitySDKRequest,
    allowed: Callable[[str], bool] | None,
    require_active: Callable[[], None] | None,
) -> HostSDKResult | HostSDKRefusal:
    binding = _binding_for(request)
    admitted = _admit(
        binding,
        service,
        agent,
        binding.grant(request),
        allowed,
        require_active,
    )
    if isinstance(admitted, HostSDKRefusal):
        return admitted
    await asyncio.to_thread(admitted.require_active)
    result = await binding.call(admitted.service, admitted.agent, request)
    if binding.recheck_active:
        await asyncio.to_thread(admitted.require_active)
    return result
