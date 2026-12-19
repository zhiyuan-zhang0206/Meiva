# meiva:note
# Peer reads on `HostCapabilityService`: the `PeerAccess` port the bridge hands the service and the
# helpers that resolve a peer row, read its status or last message on demand, and snapshot the
# cluster's hosts. The helpers keep the bridge's aliases, local-agent database and peer calls
# in one place; the service never imports the `/mcp` bridge.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Protocol, TypedDict
from uuid import UUID

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.incarnation.host_sdk import (
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.agents.to_user.delivery.sqlite_store import inline_publications_before
from base.api_contracts.agent_roster import AgentDirectoryRow
from base.api_contracts.live_chat import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_run_status_from_attached,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.status import LiveHostPeerObservation
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ..host_db import read_all_peer_cursors, read_cluster_agent_summaries

_log = logging.getLogger(__name__)


class PeerTurns(Protocol):
    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None: ...


class PeerCalls(Protocol):
    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
        authorize_source: Callable[[Connection], None],
    ) -> HostAgentResult: ...


class PeerStatusReader(Protocol):
    @property
    def endpoints(self) -> frozenset[str]: ...

    async def observe(self, node: str) -> LiveHostPeerObservation: ...


class HostSnapshot(TypedDict):
    name: str
    status: str
    local: bool
    harnesses: list[str]


@dataclass(frozen=True, slots=True)
class PeerAccess:
    writes: HostLocalWrites
    turns: PeerTurns
    calls: PeerCalls | None
    read_running: Callable[[UUID], int | None]
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]]
    peer_status: PeerStatusReader | None
    available_harnesses: tuple[str, ...]


def no_claim(_conn: Connection) -> None:
    return None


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
    host_node: str | None,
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
    if host_node == local_node or host_node is None:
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
        f"Cannot read remote last message on {host_node}: peer agent calls unavailable"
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
