# meiva:note
# Peer operations on `HostCapabilityService`: the `PeerAccess` port the bridge hands the service
# and the helpers that resolve a peer row, read its status or last message on demand, snapshot the
# cluster's hosts, and run the external-MCP message/spawn/interrupt effects. The helpers keep the
# bridge's aliases, local-agent database and peer calls in one place; the service never imports
# the `/mcp` bridge.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import Protocol, TypedDict
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import AgentLivenessState, derive_state
from base.api_contracts.conversation.inbox_delivery import InboxDelivery, delivery_argument
from base.api_contracts.harness.values import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_liveness_from_attached,
    agent_run_status_from_attached,
)
from base.api_contracts.host.agent_roster import AgentDirectoryRow
from base.api_contracts.host.peer_capability import SpawnAgentResult
from meiva.support.host_sdk import (
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import (
    LatestReplyReader,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    InterruptResult,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    ReadPeerDirectory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    NODE_CALLER,
    TurnCancelPort,
)
from meiva_meta_harness.agent_host.invocation.inbound_result import HostDeliverReply
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.host.net.read_snapshot import PeerRead

_log = logging.getLogger(__name__)


def no_claim(_conn: Connection) -> None:
    return None


class PeerCalls(Protocol):
    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
        authorize_source: Callable[[Connection], None] = no_claim,
    ) -> HostAgentResult: ...

    async def interrupt_target(
        self,
        source: UUID | None,
        target: UUID,
        message: str | None,
        operation_key: str | None,
        authorize_source: Callable[[Connection], None] = no_claim,
    ) -> InterruptResult: ...

    async def spawn_remote(
        self,
        source: UUID,
        source_alias: int | None,
        target_host: str,
        request: SpawnAgent,
        authorize_source: Callable[[Connection], None],
    ) -> int: ...

    async def spawn_remote_external(
        self, spawner: UUID, target_host: str, request: SpawnAgent
    ) -> tuple[int, UUID]: ...


class PeerBirths(Protocol):
    def resolve_host(self, target: str | None) -> str: ...

    async def create_child(
        self,
        parent: UUID,
        request: SpawnAgent,
        scope: Callable[[], AbstractContextManager[None]],
    ) -> int: ...

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> str: ...

    async def create_external_child(
        self, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[int, UUID]: ...


class PeerDelivery(Protocol):
    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        authorize_source: Callable[[Connection], None] | None = None,
    ) -> object: ...


class PeerStatusReader(Protocol):
    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]: ...


class HostSnapshot(TypedDict):
    name: str
    status: str
    local: bool
    harnesses: list[str]


class HostDeliverFn(Protocol):
    def __call__(
        self,
        *,
        target_node: str,
        target_agent: UUID,
        sender_principal: str,
        operation_key: str,
        content: str,
        kind: str = "chat",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
    ) -> Awaitable[HostDeliverReply]: ...


@dataclass(frozen=True, slots=True)
class PeerAccess:
    writes: HostLocalWrites
    turns: TurnCancelPort
    latest_reply: LatestReplyReader
    births: PeerBirths | None
    delivery: PeerDelivery | None
    calls: PeerCalls | None
    host_deliver: HostDeliverFn | None
    read_running: Callable[[UUID], str | None]
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]]
    peer_status: PeerStatusReader | None
    available_harnesses: tuple[str, ...]
    allocate_uuid: Callable[[], UUID]
    directory: ReadPeerDirectory | None = None
    read_active: Callable[[UUID], Awaitable[bool]] | None = None
    last_contact: Callable[[UUID], datetime | None] | None = None


@dataclass(frozen=True, slots=True)
class PeerStatusSnapshot:
    status: AgentRunStatus
    working: bool
    active: bool
    liveness: AgentLivenessState
    last_seen_at: datetime | None = None


def spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def peer_row(
    target: UUID,
    *,
    local_agents: Collection[UUID],
    labels: Callable[[Sequence[UUID]], Mapping[UUID, str | None]],
    alias_for: Callable[[UUID], int | None],
) -> AgentDirectoryRow:
    uuid = str(target)
    alias = alias_for(target)
    if target in local_agents:
        return AgentDirectoryRow(uuid=uuid, alias=alias, label=labels((target,))[target])
    return AgentDirectoryRow(uuid=uuid, alias=alias, label=None)


async def _local_peer_liveness(
    cluster_uuid: UUID,
    *,
    read_running: Callable[[UUID], str | None],
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None,
    read_active: Callable[[UUID], Awaitable[bool]] | None,
    last_contact: Callable[[UUID], datetime | None] | None,
) -> PeerStatusSnapshot:
    if read_attached is not None:
        attached = await read_attached(cluster_uuid)
        if attached is not None:
            status = agent_run_status_from_attached(attached)
            if attached == "unavailable":
                return PeerStatusSnapshot(
                    status,
                    working=False,
                    active=False,
                    liveness="unavailable",
                    last_seen_at=(
                        None
                        if last_contact is None
                        else await asyncio.to_thread(last_contact, cluster_uuid)
                    ),
                )
            working = attached == "running"
            active = working or (False if read_active is None else await read_active(cluster_uuid))
            return PeerStatusSnapshot(
                status,
                working=working,
                active=active,
                liveness=derive_state(reachable=True, working=working, active=active),
            )
    working = (await asyncio.to_thread(read_running, cluster_uuid)) is not None
    status = "running" if working else "idling"
    active = working or (False if read_active is None else await read_active(cluster_uuid))
    return PeerStatusSnapshot(
        status,
        working=working,
        active=active,
        liveness=derive_state(reachable=True, working=working, active=active),
    )


def _snapshot_from_agent_status(res: AgentStatusRead) -> PeerStatusSnapshot:
    if res.working is not None and res.active is not None and res.liveness is not None:
        return PeerStatusSnapshot(
            res.status,
            working=res.working,
            active=res.active,
            liveness=res.liveness,
            last_seen_at=res.last_seen_at,
        )
    working = res.status == "running"
    attached_state: AttachedRunStatus = (
        "unavailable" if res.status == "unavailable" else ("running" if working else "idle")
    )
    liveness = agent_liveness_from_attached(attached_state, working=working)
    return PeerStatusSnapshot(res.status, working=working, active=working, liveness=liveness)


async def read_peer_liveness(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    read_running: Callable[[UUID], str | None],
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None = None,
    read_active: Callable[[UUID], Awaitable[bool]] | None = None,
    last_contact: Callable[[UUID], datetime | None] | None = None,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
    authorize_source: Callable[[Connection], None] = no_claim,
) -> PeerStatusSnapshot:
    if host_node == local_node or host_node is None:
        return await _local_peer_liveness(
            cluster_uuid,
            read_running=read_running,
            read_attached=read_attached,
            read_active=read_active,
            last_contact=last_contact,
        )
    if agent_calls is None:
        return PeerStatusSnapshot(
            "unavailable", working=False, active=False, liveness="unavailable"
        )
    try:
        res = await agent_calls.call(
            source, cluster_uuid, ReadAgentStatus(target=cluster_uuid), authorize_source
        )
    except PermissionError:
        raise
    except (OSError, ValueError, NotCurrentHostError) as error:
        _log.debug("Remote Agent status unavailable (%s)", type(error).__name__)
        return PeerStatusSnapshot(
            "unavailable", working=False, active=False, liveness="unavailable"
        )
    if isinstance(res, AgentStatusRead):
        return _snapshot_from_agent_status(res)
    return PeerStatusSnapshot("unavailable", working=False, active=False, liveness="unavailable")


async def read_peer_status(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    read_running: Callable[[UUID], str | None],
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None = None,
    read_active: Callable[[UUID], Awaitable[bool]] | None = None,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
    authorize_source: Callable[[Connection], None] = no_claim,
) -> AgentRunStatus:
    snapshot = await read_peer_liveness(
        cluster_uuid=cluster_uuid,
        host_node=host_node,
        local_node=local_node,
        read_running=read_running,
        read_attached=read_attached,
        read_active=read_active,
        agent_calls=agent_calls,
        source=source,
        authorize_source=authorize_source,
    )
    return snapshot.status


async def read_peer_message(
    *,
    cluster_uuid: UUID,
    host_node: Callable[[], str | None],
    local_node: str,
    latest_reply: LatestReplyReader,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
    authorize_source: Callable[[Connection], None] = no_claim,
) -> str | None:
    try:
        local_reply = await latest_reply(cluster_uuid, authorize=lambda _state: None)
    except NotCurrentHostError:
        local_reply = None
    else:
        return local_reply
    peer_host = await asyncio.to_thread(host_node)
    if peer_host == local_node or peer_host is None:
        return None
    if agent_calls is not None:
        res = await agent_calls.call(
            source,
            cluster_uuid,
            ReadAgentLastMessage(target=cluster_uuid),
            authorize_source,
        )
        if isinstance(res, AgentLastMessageRead):
            return res.text
    raise RuntimeError(
        f"Cannot read remote last message on {peer_host}: peer agent calls unavailable"
    )


async def list_machines_snapshot(
    *,
    writes: HostLocalWrites,
    local_node: str,
    available_harnesses: tuple[str, ...],
    peer_status: PeerStatusReader | None,
) -> list[HostSnapshot]:
    nodes = writes.node.known_hosts - {local_node}
    peers = {} if peer_status is None else (await peer_status.observations(nodes)).replies
    return [
        HostSnapshot(
            name=node,
            status="online" if node == local_node or node in peers else "offline",
            local=node == local_node,
            harnesses=list(
                available_harnesses
                if node == local_node
                else peers[node].harnesses
                if node in peers
                else ()
            ),
        )
        for node in sorted(writes.node.known_hosts | {local_node})
    ]


def _resolve_send_route(
    writes: HostLocalWrites,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
) -> tuple[str | None, bool]:
    """The target's host, and whether this node read it from its own registry."""
    target_node = host_node
    try:
        place = writes.read_route_snapshot(cluster_uuid)
    except NotCurrentHostError:
        if target_node is None or target_node == local_node:
            raise
        return target_node, False
    return place.host_node, True


def _accept_local_cluster_message(
    writes: HostLocalWrites,
    cluster_uuid: UUID,
    *,
    principal: str,
    op_key: str,
    content: str,
    payload_json: str | None,
    delivery: InboxDelivery | None,
) -> int:
    accepted = writes.accept(
        InboundRequest(
            cluster_uuid,
            OriginPrincipal(principal),
            OperationKey(op_key),
            "chat",
            content,
            payload_json,
            **delivery_argument(delivery),
        )
    )
    return accepted.receipt.inbox_id


async def send_external_message(
    *,
    writes: HostLocalWrites,
    host_deliver: HostDeliverFn | None = None,
    local_node: str,
    cluster_uuid: UUID,
    host_node: str | None = None,
    principal: str,
    op_key: str,
    content: str,
    payload_json: str | None = None,
    delivery: InboxDelivery | None = None,
) -> int | None:
    target_node, routed = await asyncio.to_thread(
        _resolve_send_route, writes, cluster_uuid, host_node, local_node
    )

    async def deliver_to(node: str | None, *, local_authority: bool) -> int:
        if node == local_node and local_authority:
            return await asyncio.to_thread(
                _accept_local_cluster_message,
                writes,
                cluster_uuid,
                principal=principal,
                op_key=op_key,
                content=content,
                payload_json=payload_json,
                delivery=delivery,
            )
        if node is None or node == local_node or host_deliver is None:
            raise RuntimeError(f"Cannot route message to host {node}: peer delivery unavailable")
        receipt = await host_deliver(
            target_node=node,
            target_agent=cluster_uuid,
            sender_principal=principal,
            operation_key=op_key,
            content=content,
            kind="chat",
            payload_json=payload_json,
            delivery=delivery,
        )
        return receipt.inbox_id

    try:
        return await deliver_to(target_node, local_authority=routed)
    except NotHomeError as exc:
        refreshed, local_authority = await asyncio.to_thread(
            _resolve_send_route, writes, cluster_uuid, exc.host, local_node
        )
        if refreshed == target_node:
            # The previous host can learn the move before our own registry catches up.
            refreshed, local_authority = exc.host, False
        if refreshed is None or refreshed == target_node:
            raise
        return await deliver_to(refreshed, local_authority=local_authority)


async def spawn_external_agent(
    *,
    births: PeerBirths,
    params: Mapping[str, object],
    spawner_uuid: UUID,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    agent_calls: PeerCalls | None,
) -> SpawnAgentResult:
    raw = dict(params)
    if isinstance(raw.get("harness"), str):
        raw["harness"] = Harness(str(raw["harness"]))
    request = SpawnAgent.model_validate(raw)
    target_host = births.resolve_host(request.machine)
    if target_host == local_node:
        alias, agent_uuid = await births.create_external_child(request, spawner=spawner_uuid)
        harness = provider_roster.get(agent_uuid) or request.harness
        return SpawnAgentResult.model_validate(
            {
                "alias": alias,
                "uuid": str(agent_uuid),
                "harness": harness,
                "model": request.model,
                "machine": local_node,
            }
        )
    if agent_calls is not None:
        alias, child = await agent_calls.spawn_remote_external(spawner_uuid, target_host, request)
        return SpawnAgentResult.model_validate(
            {
                "alias": alias,
                "uuid": str(child),
                "harness": request.harness,
                "model": request.model,
                "machine": target_host,
            }
        )
    raise RuntimeError(f"Remote spawn on {target_host} requires peer agent calls on this host")


async def interrupt_external_agent(
    *,
    writes: HostLocalWrites,
    turns: TurnCancelPort,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    allocate_op_key: Callable[[], str],
    agent_calls: PeerCalls | None,
    message: str | None,
    operation_key: str | None,
) -> InterruptResult:
    reason = message if message is not None and message.strip() else None
    if host_node == local_node or host_node is None:
        turn_id = turns.running_turn_id(cluster_uuid)
        if reason is None:
            inbox_id = turns.running_inbox(cluster_uuid)
            interrupted = turn_id is not None and turns.request_cancel(
                cluster_uuid, turn_id=turn_id
            )
            return InterruptResult(
                interrupted=interrupted, inbox_id=inbox_id if interrupted else None
            )
        digest = sha256((operation_key or allocate_op_key()).encode()).hexdigest()
        _ = await asyncio.to_thread(writes.read_route_snapshot, cluster_uuid)
        request = InboundRequest(
            cluster_uuid,
            EXTERNAL_MCP_PRINCIPAL,
            OperationKey(f"ext-interrupt:{digest}"),
            "chat",
            reason,
        )
        interrupted, inbox_id = turns.interrupt_with_reason(
            request, selected=turn_id, authorize=lambda _state: None
        )
        return InterruptResult(interrupted=interrupted, inbox_id=inbox_id)
    if agent_calls is not None:
        return await agent_calls.interrupt_target(
            NODE_CALLER, cluster_uuid, None if reason is None else reason.strip(), operation_key
        )
    raise RuntimeError(
        f"Cannot interrupt remote agent on {host_node}: peer agent calls unavailable"
    )
