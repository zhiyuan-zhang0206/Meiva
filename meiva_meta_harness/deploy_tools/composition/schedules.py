"""Compose this Host's schedule engine and its routes to other Hosts."""

import asyncio

from meiva_meta_harness.agent_host.daemon.schedules.builtin_schedules import BuiltinSchedule
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    reconcile_builtins_at_start,
    release_builtins,
    script_launch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker
from meiva_meta_harness.fleet.schedules import bind_schedule_peers


async def _reconcile_builtins(
    process: HostProcess, writes: HostLocalWrites
) -> tuple[BuiltinSchedule, ...]:
    builtins = await asyncio.to_thread(release_builtins, process.schedules)
    await asyncio.to_thread(
        reconcile_builtins_at_start,
        writes,
        builtins,
        timezone=process.timezone_name,
        now=process.clock.now(),
    )
    return builtins


async def compose_schedule_engine(
    process: HostProcess,
    writes: HostLocalWrites,
    workers: BirthWorkers,
    delivery: AgentMessageDelivery,
    sdk: HostSDKServer,
) -> HostScheduleEngine:
    """The engine of this Host's schedules, told when an Agent leaves."""
    engine = HostScheduleEngine(
        HostScheduleDatabases(writes, lambda: tuple(workers.active)),
        HostScheduleSink(delivery, asyncio.get_running_loop()),
        script_launch(
            process.schedules,
            sdk_socket=sdk.path,
            agent_workspace=workers.workspaces.__getitem__,
            builtins=await _reconcile_builtins(process, writes),
        ),
        process.clock.now,
        timers=process.clock.timers,
        register_process=sdk.register_schedule_process,
    )
    workers.release_schedules = engine.release
    return engine


def schedule_routes(
    sched_service: HostSchedulesService, peer: PeerWorker | None
) -> tuple[HostSchedulesService, tuple[PeerRoute, ...]]:
    sched_peer = ()
    if peer is not None:
        sched_service, peer_schedules = bind_schedule_peers(
            sched_service,
            peer.exchange,
            frozenset(peer.endpoints or {}),
        )
        path, handler, limit = peer_schedules.route_spec()
        sched_peer = (PeerRoute(path, handler, limit),)
    return sched_service, sched_peer
