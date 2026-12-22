"""Start what gives a new Agent its birth and its alias."""

import asyncio
from collections.abc import Callable
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    ManagedBirthState,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import CheckModel
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import (
    BirthWorkers,
    start_birth_service,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    ShownLabels,
    birth_displays,
    birth_labels,
)
from meiva_meta_harness.fleet.aliases import FleetAliasSync
from meiva_meta_harness.fleet.runtime import PeerWorker


async def start_births(
    managed: ManagedBirthState | None,
    sdk: HostSDKServer,
    fleet: FleetAliasStore,
    peer: PeerWorker | None,
    workers: BirthWorkers,
    new_claim_id: Callable[[], str],
    check_model: CheckModel,
) -> tuple[FleetAliasSync, ManagedBirthService | None]:
    """The alias sync, and the birth service that names each new Agent through it."""
    writes, active = workers.writes, workers.active
    labels = ShownLabels(
        writes,
        birth_labels(workers.harness.store.entries),
        birth_displays(workers.harness.store.entries),
    )

    async def unnamed() -> tuple[UUID, ...]:
        agents = tuple(agent for agent in active if fleet.alias(agent) is None)
        facts = await asyncio.to_thread(labels.facts, agents)
        return tuple(sorted(agent for agent, found in facts.items() if found.shown))

    alias_sync = FleetAliasSync(
        fleet,
        exchange=None if peer is None else peer.exchange,
        peers=writes.node.known_hosts - {writes.node.local_node},
        unnamed=unnamed,
        new_claim_id=new_claim_id,
    )
    births = await start_birth_service(
        managed, sdk, fleet, alias_sync.alias_at_birth, workers, check_model
    )
    return alias_sync, births
