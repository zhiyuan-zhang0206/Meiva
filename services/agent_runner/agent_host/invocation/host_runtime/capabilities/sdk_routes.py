# meiva:note
# The Unix-socket transport of `HostCapabilityService`: one capability request of an agent the
# host runs, answered in the socket's wire shape. `HostSDKServer` authenticates the caller and
# checks its SDK grants (`sdk_name`) before it hands the request here; the `/mcp` tools of an
# external agent reach the same service through `HostExternalMcpBridge`.

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import assert_never
from uuid import UUID

from typing_extensions import TypeIs

from base.agents.incarnation.host_capability_wire import (
    BornChainRead,
    CreateSchedule,
    HostCapabilityCall,
    HostCapabilityResult,
    ManageSchedule,
    MemorySearchRead,
    ReadBornChain,
    ScheduleWritten,
    SearchMemory,
)
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    HostSDKRefusal,
    HostSDKRequest,
    ReadAgentDirectory,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ScheduleDirectoryRead,
)

from .bindings import AGENT_DIRECTORY
from .decisions import schedule_spec, sdk_schedule_row
from .reads import memory_hits
from .service import HostCapabilityService

_CAPABILITY_REQUESTS = (
    AGENT_DIRECTORY.sdk_request,
    CreateSchedule,
    ManageSchedule,
    SearchMemory,
    ReadBornChain,
)


def is_capability_request(
    request: HostSDKRequest,
) -> TypeIs[HostCapabilityCall | ReadAgentDirectory]:
    return isinstance(request, _CAPABILITY_REQUESTS)


# meiva:note
# The `meiva.*` member a request acts as, the name an agent's `sdk_disable` turns it off by.
# The birth-chain read is framework context, not an SDK member, so no grant covers it.
def sdk_name(request: HostCapabilityCall) -> str | None:
    match request:
        case CreateSchedule():
            return f"schedules.{request.trigger_kind}"
        case ManageSchedule():
            return f"schedules.{request.operation}"
        case SearchMemory():
            return "memory.search"
        case ReadBornChain():
            return None
        case _:
            assert_never(request)


async def _read_directory(
    service: HostCapabilityService | None,
    request: ReadAgentDirectory,
    allowed: Callable[[str], bool] | None,
    require_active: Callable[[], None] | None,
) -> AgentDirectoryRead | HostSDKRefusal:
    if require_active is None or allowed is None or not allowed(AGENT_DIRECTORY.sdk_grant):
        return HostSDKRefusal(reason="unauthorized")
    if service is None:
        return HostSDKRefusal(reason="cluster_unavailable")
    await asyncio.to_thread(require_active)
    query = AGENT_DIRECTORY.query.model_validate(request, from_attributes=True)
    page = await AGENT_DIRECTORY.read(service, query)
    await asyncio.to_thread(require_active)
    return AgentDirectoryRead(agents=page.agents, next_cursor=page.next_cursor, total=page.total)


async def dispatch(
    service: HostCapabilityService | None,
    agent: UUID | None,
    request: HostCapabilityCall | ReadAgentDirectory,
    allowed: Callable[[str], bool] | None,
    require_active: Callable[[], None] | None,
) -> HostCapabilityResult | AgentDirectoryRead | HostSDKRefusal:
    if isinstance(request, ReadAgentDirectory):
        return await _read_directory(service, request, allowed, require_active)
    if service is None or agent is None or require_active is None or allowed is None:
        return HostSDKRefusal(reason="unavailable" if service is None else "unauthorized")
    return await _answer(service, agent, request, allowed, require_active)


# meiva:note
# `allowed` says whether the caller's SDK grants include a member; `require_active` raises unless
# the caller is still the live registered process of an agent this host currently runs.
async def _answer(
    service: HostCapabilityService,
    agent: UUID,
    request: HostCapabilityCall,
    allowed: Callable[[str], bool],
    require_active: Callable[[], None],
) -> HostCapabilityResult | HostSDKRefusal:
    name = sdk_name(request)
    if name is not None and not allowed(name):
        return HostSDKRefusal(reason="unauthorized")
    await asyncio.to_thread(require_active)
    match request:
        case CreateSchedule():
            try:
                row = await service.create_schedule(schedule_spec(request), creator=agent)
            except LookupError:
                return HostSDKRefusal(reason="unknown_alias")
            return ScheduleWritten(row=sdk_schedule_row(row))
        case ManageSchedule():
            try:
                row = await service.manage_schedule(
                    request.schedule_id, request.operation, caller=agent
                )
            except LookupError:
                return HostSDKRefusal(reason="schedule_not_found")
            return ScheduleWritten(row=sdk_schedule_row(row))
        case SearchMemory():
            rows = await service.memory_search(
                request.query,
                k=request.k,
                purpose=request.purpose,
                exclude=frozenset(request.exclude),
                deadline_s=request.deadline_seconds,
            )
            hits = memory_hits(rows, k=request.k)
            return MemorySearchRead(hits=hits)
        case ReadBornChain():
            return BornChainRead(ancestors=service.born_chain(agent))
        case _:
            assert_never(request)


# meiva:note
# `meiva.schedules.list()` and `get()` of an agent the host runs: its own schedules, read from
# its `agent.db` through the engine. A schedule that is not the caller's is unknown to it.
async def read_schedules(
    service: HostCapabilityService,
    agent: UUID,
    request: ReadScheduleDirectory | ReadScheduleDetails,
    allowed: Callable[[str], bool],
    require_active: Callable[[], None],
) -> ScheduleDirectoryRead | HostSDKRefusal:
    if not allowed(
        "schedules.list" if isinstance(request, ReadScheduleDirectory) else "schedules.get"
    ):
        return HostSDKRefusal(reason="unauthorized")
    await asyncio.to_thread(require_active)
    if isinstance(request, ReadScheduleDirectory):
        rows = await service.list_schedules(agent)
        return ScheduleDirectoryRead(rows=tuple(sdk_schedule_row(row) for row in rows))
    try:
        row = await service.get_schedule(request.schedule_id, agent)
    except LookupError:
        return HostSDKRefusal(reason="schedule_not_found")
    return ScheduleDirectoryRead(rows=(sdk_schedule_row(row),))
