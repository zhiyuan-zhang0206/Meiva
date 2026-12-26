"""What one Host runs beside its core, by name, and how `/healthz` reports it."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Protocol

from base.api_contracts.host.health import BesideCoreHealth, UnstartedAgent
from base.daemon.side_services import SideService, SideServices, always
from base.paths import desktop_peer_socket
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
from meiva_meta_harness.fleet.desktop_mcp import CallerLookup, serve_desktop_peer
from meiva_meta_harness.fleet.listener import PeerRoute, StreamPeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker, serve_peer_worker
from meiva_meta_harness.fleet.user.user_relay import UserRelay


async def start_side_services(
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
    checks: Mapping[str, Callable[[], None]],
) -> SideServices:
    """Everything this Host runs beside its core, but for its two listeners. `checks` are what only
    has to be opened and to stay so, by name."""
    # First, so that no loop below is under way while these are waited for.
    for name, check in {"attention": usage.activity.attention.check, **checks}.items():
        await side.keep_open(name, check)
    stop = side.stop
    _ = side.start("shells", lambda service: shells.serve(stop, service.up))
    # A script run never outlives the Host, and it outlives a failure of the engine's loop.
    _ = side.start("schedules", partial(run_schedule_engine, engine, stop), close=engine.stop)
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
    _ = side.start("aliases", lambda service: alias_sync.run(stop, service.up))
    return side


def side_health(
    side: SideServices, writes: HostLocalWrites, *, no_agent_database_opens: bool, quiescing: bool
) -> dict[str, object]:
    """What `/healthz` says of everything but the core; none of it makes the Host unhealthy."""
    health = BesideCoreHealth(
        side_services=side.health(),
        unstarted_agents=tuple(
            UnstartedAgent(agent=agent, reason=why.reason)
            for agent, why in sorted(writes.unstarted.copy().items())
        ),
        no_agent_database_opens=no_agent_database_opens,
        quiescing=quiescing,
    )
    return health.model_dump(mode="json")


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
    alias_sync: FleetAliasSync,
) -> None:
    async def serve(service: SideService) -> None:
        def opened() -> None:
            service.up()
            # Whoever could not ask this Host back until now does so once it is asked again.
            alias_sync.wake()

        await serve_peer_worker(
            peer, home, process.image, stop, opened, user=user, extra_routes=routes
        )

    _ = side.start("other Hosts", serve)


def start_desktop_peer(
    side: SideServices,
    peer: PeerWorker,
    home: Path,
    stop: asyncio.Event,
    *,
    euid: int,
    caller_lookup: CallerLookup | None = None,
) -> None:
    desktop_mcp = peer.desktop_mcp
    if desktop_mcp is None:
        return
    socket_path = desktop_peer_socket(home)
    _ = side.start(
        "desktop peer",
        lambda service: serve_desktop_peer(
            socket_path,
            desktop_mcp,
            stop,
            service.up,
            euid=euid,
            caller_lookup=caller_lookup,
        ),
    )
