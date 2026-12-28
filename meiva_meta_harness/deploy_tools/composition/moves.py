"""Compose this Host's side of moving Agents between Hosts."""

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.birth import fresh_agent
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.moving.source import SourceHost
from meiva_meta_harness.agent_host.moving.target import TargetHost
from meiva_meta_harness.agent_host.transfer.manifest import Root
from meiva_meta_harness.fleet.moving import HostMoves
from meiva_meta_harness.fleet.runtime import PeerWorker


async def compose_moves(
    workers: BirthWorkers,
    registry: HostRegistry,
    shells: HostShells,
    lookup_alias: Callable[[int], Awaitable[UUID | None]],
    peer: PeerWorker | None,
    aliases: FleetAliasStore,
) -> HostMoves:
    """Also holds back every Agent this Host is committed to move, so call it before any starts."""
    process, home = workers.process, workers.home
    roots = {
        Root.HOST_HOME: home,
        Root.MEIVA_HOME: process.homes.meiva_home,
        # Not resolved: a broken link here must not stop the Host, only fail a move.
        Root.CLAUDE_HOME: process.user_home / ".claude",
        Root.CODEX_HOME: process.user_home / ".codex",
    }
    source = SourceHost(
        workers,
        registry,
        shells,
        roots,
        process.image.sha,
        partial(fresh_agent, process.clock),
        aliases,
    )
    await asyncio.to_thread(source.hold_committed)
    target = TargetHost(
        workers, registry, shells, roots, process.image.sha, process.config, aliases
    )
    await asyncio.to_thread(target.clear_interrupted)
    return HostMoves(source, target, None if peer is None else peer.exchange, lookup_alias)
