"""Compose the host's create-agent service, restart catalogue, and peer routes."""

from __future__ import annotations

from functools import partial
from uuid import UUID

from base.api_contracts.host.agents.create_agent import CreateAgentResult, CreateAgentSubmission
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.host_runtime.birth import ManagedBirthService
from mmhr.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from mmhr.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
)
from mmhr.agent_host.invocation.host_runtime.provider_settings import (
    HarnessRestartCatalogue,
)
from mmhr.agent_host.invocation.host_runtime.serve.create_agent import (
    HostCreateAgentService,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.harness_restart import (
    bind_harness_restarts,
)
from mmhr.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from mmhr.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from mmhr.fleet.create_agent import (
    create_agent_options_peer_route,
    create_agent_peer_route,
    post_remote_create_agent,
    pull_create_agent_options,
)
from mmhr.fleet.listener import PeerRoute
from mmhr.fleet.runtime import PeerWorker


def compose_create_agent_service(
    process: HostProcess,
    harness: RuntimeHarnesses,
    delivery_service: DeliveryService,
    inbox: QueueWake,
    provider_roster: dict[UUID, Harness],
    lifecycle: LifecycleAccess,
    known_hosts: frozenset[str],
    birth_service: ManagedBirthService | None,
    peer: PeerWorker | None,
    catalogue: HarnessRestartCatalogue,
) -> tuple[HostCreateAgentService, tuple[PeerRoute, ...]]:
    bind_harness_restarts(
        process,
        harness,
        delivery_service,
        inbox,
        provider_roster,
        lifecycle,
        catalogue=catalogue,
    )
    exchange = None if peer is None else peer.exchange
    create_remote = None
    if exchange is not None:

        async def _create_remote(
            target: str, submission: CreateAgentSubmission
        ) -> CreateAgentResult:
            return await post_remote_create_agent(
                exchange, target, ingress=process.config.node, submission=submission
            )

        create_remote = _create_remote

    service = HostCreateAgentService(
        node=process.config.node,
        known_hosts=known_hosts,
        catalogue=catalogue,
        birth_service=birth_service,
        pull_peers=partial(pull_create_agent_options, exchange),
        create_remote=create_remote,
    )
    routes = (
        create_agent_options_peer_route(service.local_options),
        create_agent_peer_route(process.config.node, known_hosts, service.create_local),
    )
    return service, routes
