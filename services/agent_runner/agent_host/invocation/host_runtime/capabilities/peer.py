# meiva:note
# Peer operations on `HostCapabilityService`: the `PeerAccess` port the bridge hands the service
# and the helpers that resolve a peer row, read its status or last message on demand, snapshot the
# cluster's hosts, and run the external-MCP message/spawn/interrupt effects. The helpers keep the
# bridge's aliases, local-agent database and peer calls in one place; the service never imports
# the `/mcp` bridge.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection
from typing import Protocol, TypedDict
from uuid import UUID

from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.host_sdk import (
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from base.agents.to_user.delivery.sqlite_store import inline_publications_before
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import AgentDirectoryRow
from base.api_contracts.inbox_delivery import InboxDelivery, delivery_argument
from base.api_contracts.live_chat import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_run_status_from_attached,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.status import LiveHostPeerObservation
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnRecord,
)

from ..host_db import read_all_peer_cursors, read_cluster_agent_summaries
from ..peer.agent_calls import NODE_CALLER

_log = logging.getLogger(__name__)


def no_claim(_conn: Connection) -> None:
    return None


class PeerTurns(Protocol):
    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None: ...

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: int | None, authorize: HostScopeCheck
    ) -> tuple[bool, HostTurnRecord | None]: ...

    def signal_cancel(self, agent: UUID, record: HostTurnRecord) -> None: ...

    def request_cancel(self, agent: UUID, inbox_id: int) -> HostTurnRecord: ...


class PeerCalls(Protocol):
    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
        authorize_source: Callable[[Connection], None] = no_claim,
    ) -> HostAgentResult: ...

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
    ) -> int: ...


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
        self, parent: UUID | None, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[int, UUID]: ...

    def lookup(self, alias: int) -> UUID | None: ...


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
    @property
    def endpoints(self) -> frozenset[str]: ...

    async def observe(self, node: str) -> LiveHostPeerObservation: ...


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
    ) -> Awaitable[dict[str, object]]: ...


@dataclass(frozen=True, slots=True)
class PeerAccess:
    writes: HostLocalWrites
    turns: PeerTurns
    births: PeerBirths | None
    delivery: PeerDelivery | None
    calls: PeerCalls | None
    host_deliver: HostDeliverFn | None
    read_running: Callable[[UUID], int | None]
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]]
    peer_status: PeerStatusReader | None
    available_harnesses: tuple[str, ...]
    allocate_uuid: Callable[[], UUID]


def spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def peer_row(
    target: UUID,
    *,
    open_db: Callable[[], AbstractContextManager[Connection]],
    local_agents: Collection[UUID],
    labels: Callable[[Sequence[UUID]], Mapping[UUID, str | None]],
    alias_for: Callable[[UUID], int | None],
) -> AgentDirectoryRow:
    uuid = str(target)
    alias = alias_for(target)
    if target in local_agents:
        return AgentDirectoryRow(uuid=uuid, alias=alias, label=labels((target,))[target])
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_uuid == uuid:
                return AgentDirectoryRow(
                    uuid=uuid, alias=alias or summary.agent_id, label=summary.name
                )
    return AgentDirectoryRow(uuid=uuid, alias=alias, label=None)


def latest_inline(writes: HostLocalWrites, agent: UUID) -> str | None:
    try:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            rows = inline_publications_before(conn, MAX_SEQ, 1)
            return rows[0].content if rows else None
    except NotCurrentHostError:
        return None


def cluster_host_node(
    writes: HostLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
    cluster_uuid: UUID,
) -> str | None:
    try:
        place = writes.read_route_snapshot(cluster_uuid)
        return place.host_node
    except NotCurrentHostError:
        with open_db() as conn:
            for summary in read_cluster_agent_summaries(conn):
                if summary.agent_uuid == str(cluster_uuid):
                    return summary.host
        return None


async def read_peer_status(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    read_running: Callable[[UUID], int | None],
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None = None,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
    authorize_source: Callable[[Connection], None] = no_claim,
) -> AgentRunStatus:
    if host_node == local_node or host_node is None:
        if read_attached is not None:
            attached = await read_attached(cluster_uuid)
            if attached is not None:
                return agent_run_status_from_attached(attached)
        running = await asyncio.to_thread(read_running, cluster_uuid)
        return "running" if running is not None else "idling"
    if agent_calls is not None:
        try:
            res = await agent_calls.call(
                source, cluster_uuid, ReadAgentStatus(target=cluster_uuid), authorize_source
            )
        except PermissionError:
            raise
        except (OSError, ValueError, NotCurrentHostError) as error:
            _log.debug("Remote Agent status unavailable (%s)", type(error).__name__)
            return "unavailable"
        if isinstance(res, AgentStatusRead):
            return res.status
    return "unavailable"


async def read_peer_message(
    *,
    cluster_uuid: UUID,
    host_node: Callable[[], str | None],
    local_node: str,
    writes: HostLocalWrites,
    turns: PeerTurns,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
    authorize_source: Callable[[Connection], None] = no_claim,
) -> str | None:
    message = await asyncio.to_thread(latest_inline, writes, cluster_uuid)
    if message is not None:
        return message
    peer_host = await asyncio.to_thread(host_node)
    if peer_host == local_node or peer_host is None:
        return await turns.read_latest_reply(cluster_uuid, authorize=lambda _state: None)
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
    open_db: Callable[[], AbstractContextManager[Connection]],
    local_node: str,
    available_harnesses: tuple[str, ...],
    peer_status: PeerStatusReader | None,
) -> list[HostSnapshot]:
    def _read() -> tuple[list[str], dict[str, bool], dict[str, set[str]]]:
        nodes = sorted(writes.node.known_hosts)
        with open_db() as conn:
            cursors = {
                host: cursor.reachable for host, cursor in read_all_peer_cursors(conn).items()
            }
            harnesses_by_host: dict[str, set[str]] = {}
            for summary in read_cluster_agent_summaries(conn):
                if summary.harness:
                    harnesses_by_host.setdefault(summary.host, set()).add(summary.harness)
        return nodes, cursors, harnesses_by_host

    nodes, cursors, harnesses_by_host = await asyncio.to_thread(_read)
    if local_node not in nodes:
        nodes.insert(0, local_node)
    out: list[HostSnapshot] = []
    for node_id in nodes:
        if node_id == local_node:
            out.append(
                {
                    "name": node_id,
                    "status": "online",
                    "local": True,
                    "harnesses": list(available_harnesses),
                }
            )
            continue
        status = "unknown"
        if peer_status is not None and node_id in peer_status.endpoints:
            obs = await peer_status.observe(node_id)
            status = (
                "online"
                if obs.state == "responding"
                else "offline"
                if obs.state == "unavailable"
                else "unknown"
            )
        elif node_id in cursors:
            status = "online" if cursors[node_id] else "offline"
        out.append(
            {
                "name": node_id,
                "status": status,
                "local": False,
                "harnesses": sorted(harnesses_by_host.get(node_id, set())),
            }
        )
    return out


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
    if target_node == local_node and routed:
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
    if target_node is not None and target_node != local_node and host_deliver is not None:
        res = await host_deliver(
            target_node=target_node,
            target_agent=cluster_uuid,
            sender_principal=principal,
            operation_key=op_key,
            content=content,
            kind="chat",
            payload_json=payload_json,
            delivery=delivery,
        )
        inbox_id = res.get("inbox_id")
        return inbox_id if isinstance(inbox_id, int) and not isinstance(inbox_id, bool) else None
    raise RuntimeError(
        f"Cannot route message to remote host {target_node}: peer delivery unavailable"
    )


async def spawn_external_agent(
    *,
    births: PeerBirths,
    params: Mapping[str, object],
    spawner_uuid: UUID,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    agent_calls: PeerCalls | None,
    resolve_fork_parent: Callable[[int | str], UUID],
) -> dict[str, object]:
    raw = dict(params)
    fork_from = raw.pop("fork_from", None)
    if isinstance(raw.get("harness"), str):
        raw["harness"] = Harness(str(raw["harness"]))
    request = SpawnAgent.model_validate(raw)
    parent_uuid: UUID | None = None
    if fork_from is not None:
        if not isinstance(fork_from, int | str) or isinstance(fork_from, bool):
            raise ValueError("fork_from must be an agent alias or UUID")
        parent_uuid = await asyncio.to_thread(resolve_fork_parent, fork_from)
    target_host = births.resolve_host(request.machine)
    if target_host == local_node:
        alias, agent_uuid = await births.create_external_child(
            parent_uuid, request, spawner=spawner_uuid
        )
        harness = provider_roster.get(agent_uuid) or request.harness
        return {
            "alias": alias,
            "uuid": str(agent_uuid),
            "harness": None if harness is None else harness.value,
            "model": request.model,
            "machine": local_node,
            **({"fork_from": fork_from} if fork_from is not None else {}),
        }
    if agent_calls is not None:
        alias = await agent_calls.spawn_remote_external(spawner_uuid, target_host, request)
        child_uuid = await asyncio.to_thread(births.lookup, alias)
        return {
            "alias": alias,
            "uuid": None if child_uuid is None else str(child_uuid),
            "harness": None if request.harness is None else request.harness.value,
            "model": request.model,
            "machine": target_host,
            **({"fork_from": fork_from} if fork_from is not None else {}),
        }
    raise RuntimeError(f"Remote spawn on {target_host} requires peer agent calls on this host")


async def interrupt_external_agent(
    *,
    writes: HostLocalWrites,
    turns: PeerTurns,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    alias: int | None,
    read_running: Callable[[UUID], int | None],
    allocate_op_key: Callable[[], str],
    agent_calls: PeerCalls | None,
    message: str | None,
    operation_key: str | None,
) -> dict[str, object]:
    if host_node == local_node or host_node is None:
        running = await asyncio.to_thread(read_running, cluster_uuid)
        if message is not None and message.strip():
            op_key = operation_key or allocate_op_key()
            digest = sha256(op_key.encode()).hexdigest()

            def _interrupt_local() -> tuple[bool, int | None]:
                _ = writes.read_route_snapshot(cluster_uuid)
                req = InboundRequest(
                    cluster_uuid,
                    EXTERNAL_MCP_PRINCIPAL,
                    OperationKey(f"ext-interrupt:{digest}"),
                    "chat",
                    message,
                )
                stopped, record = turns.interrupt_with_reason(
                    req,
                    selected=running,
                    authorize=lambda _state: None,
                )
                if record is not None:
                    turns.signal_cancel(cluster_uuid, record)
                return stopped, None if record is None else record.inbox_id

            interrupted, stopped_inbox = await asyncio.to_thread(_interrupt_local)
            return {
                "agent_uuid": str(cluster_uuid),
                "interrupted": interrupted,
                "inbox_id": stopped_inbox,
                "message": message,
                "operation_key": op_key,
            }
        if running is None:
            return {"agent_uuid": str(cluster_uuid), "interrupted": False}
        inbox_id = running
        _ = await asyncio.to_thread(lambda: turns.request_cancel(cluster_uuid, inbox_id))
        return {"agent_uuid": str(cluster_uuid), "interrupted": True, "inbox_id": inbox_id}

    if agent_calls is not None:
        reason = (
            message.strip()
            if message is not None and message.strip()
            else "Interrupted by external MCP agent"
        )
        res = await agent_calls.call(
            NODE_CALLER,
            cluster_uuid,
            InterruptAgent(target=alias or 1, message=reason, operation_key=operation_key),
        )
        interrupted = getattr(res, "interrupted", False)
        return {
            "agent_uuid": str(cluster_uuid),
            "interrupted": bool(interrupted),
            "host": host_node,
            "message": message,
            "operation_key": operation_key,
        }
    raise RuntimeError(
        f"Cannot interrupt remote agent on {host_node}: peer agent calls unavailable"
    )
