"""What one Host runs beside its core, by name, and how `/healthz` reports it."""

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Protocol

from base.api_contracts.host.health import HostHealth, UnstartedAgent
from base.daemon.side_services import SideService, SideServices, always
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    run_schedule_engine,
    serve_builtin_schedules,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageServices,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import HostScheduleEngine
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.browser_http.server import BrowserListenerConfig
from meiva_meta_harness.fleet.aliases import FleetAliasSync
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, serve_peer_worker
from meiva_meta_harness.fleet.user.user_relay import UserRelay


def start_side_services(
    side: SideServices,
    process: HostProcess,
    shells: HostShells,
    usage: HostUsageServices,
    live_status: HostStatusService,
    hub: EventHub,
    engine: HostScheduleEngine,
    writes: HostLocalWrites,
    alias_sync: FleetAliasSync,
    *,
    timezone: str | None,
) -> SideServices:
    """Everything this Host runs beside its core, but for its two listeners."""
    stop = side.stop
    _ = side.start("shells", lambda service: shells.serve(stop, service.up))
    _ = side.start("attention", lambda _service: asyncio.to_thread(usage.activity.attention.open))
    _ = side.start("schedules", partial(run_schedule_engine, engine, stop))
    _ = side.start(
        "built-in schedules",
        lambda _service: serve_builtin_schedules(
            process.schedules,
            writes,
            engine,
            timezone=timezone,
            now=process.clock.now,
        ),
    )
    _ = side.start("balances", always(partial(live_status.run, stop)))
    _ = side.start("webhooks", always(partial(hub.run_webhook_worker, stop)))
    _ = side.start("aliases", always(partial(alias_sync.run, stop)))
    return side


def side_health(side: SideServices, writes: HostLocalWrites) -> dict[str, object]:
    """What `/healthz` says of everything but the core; none of it makes the Host unhealthy."""
    health = HostHealth(
        side_services=side.health(),
        unstarted_agents=tuple(
            UnstartedAgent(agent=agent, reason=why.reason)
            for agent, why in sorted(writes.unstarted.copy().items())
        ),
    )
    return health.model_dump(mode="json", exclude={"sha"})


class _ServeBrowser(Protocol):
    def __call__(
        self, browser: BrowserListenerConfig, *, ready: Callable[[], None]
    ) -> Awaitable[None]: ...


def start_browser(
    side: SideServices,
    browser: BrowserListenerConfig | None,
    serve: _ServeBrowser,
) -> tuple[asyncio.Task[None], ...]:
    if browser is None:
        return ()
    return (side.start("browser", lambda service: serve(browser, ready=service.up)),)


def start_peer_listener(
    side: SideServices,
    peer: PeerWorker,
    home: Path,
    process: HostProcess,
    stop: asyncio.Event,
    user: UserRelay | None,
    routes: tuple[PeerRoute | StreamPeerRoute, ...],
) -> None:
    async def serve(service: SideService) -> None:
        await serve_peer_worker(
            peer, home, process.image, stop, service.up, user=user, extra_routes=routes
        )

    _ = side.start("other Hosts", serve)
