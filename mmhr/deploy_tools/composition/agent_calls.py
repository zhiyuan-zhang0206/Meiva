"""Composition wiring for cross-host agent call routing and remote birth callbacks."""

from dataclasses import replace
from functools import partial
from uuid import UUID

from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SpawnAgent
from mmhr.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.birth import ManagedBirthService
from mmhr.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
)
from mmhr.agent_host.invocation.host_runtime.interactions.fork import (
    HostForkService,
)
from mmhr.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from mmhr.agent_host.invocation.host_runtime.user_views.agent_calls import (
    ReadLiveness,
)
from mmhr.fleet.agents.agent_calls import AgentPeerCalls
from mmhr.fleet.runtime import PeerWorker

from .fork import run_remote_fork


def register_agent_calls(
    process: HostProcess,
    writes: HostLocalWrites,
    turns: DeliveryService,
    delivery: AgentMessageDelivery,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    *,
    projection: ProjectionReader,
    birth_service: ManagedBirthService | None = None,
    fork_service: HostForkService | None = None,
    attached_status: AttachedRunStatusReader,
    read_liveness: ReadLiveness | None = None,
) -> tuple[PeerWorker | None, AgentPeerCalls | None]:
    """Attach `AgentPeerCalls` to the peer worker when SDK and peer transport are enabled."""
    if peer is None or sdk is None or not process.config.enable_sdk or process.read_nonce is None:
        return peer, None

    async def _remote_birth(parent: UUID, request: SpawnAgent) -> tuple[UUID, int | None]:
        if request.fork_from is not None:
            return await run_remote_fork(fork_service, parent, request)
        if birth_service is None:
            raise RuntimeError("Remote spawn is unavailable on this node")
        return await birth_service.create_remote_child(parent, request)

    async def _external_birth(request: SpawnAgent, *, spawner: UUID) -> tuple[UUID, int | None]:
        if request.fork_from is not None:
            return await run_remote_fork(fork_service, spawner, request)
        if birth_service is None:
            raise RuntimeError("Remote spawn is unavailable on this node")
        return await birth_service.create_external_child(request, spawner=spawner)

    agent_calls = AgentPeerCalls(
        writes,
        turns,
        process.read_nonce,
        delivery,
        projection=projection,
        exchange=peer.exchange,
        remote_birth=None if birth_service is None and fork_service is None else _remote_birth,
        external_birth=None if birth_service is None and fork_service is None else _external_birth,
        read_attached_status=attached_status.read_if_attached,
        read_liveness=read_liveness,
        last_contact=partial(read_last_contact, writes.node.host_db),
    )
    return replace(peer, agent_calls=agent_calls), agent_calls
