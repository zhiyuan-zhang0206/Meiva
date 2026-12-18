from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from hashlib import sha256
from pathlib import Path, PurePosixPath
from sqlite3 import Connection
from typing import Literal, Protocol
from uuid import UUID

from pydantic import TypeAdapter

from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    AgentLastMessageRead,
    AgentStatusRead,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor

from ...birth import ManagedBirthService
from ...config import ManagedBirthFacts
from ...host_db import (
    ExternalAgentStore,
    read_all_peer_cursors,
    read_cluster_agent_summaries,
)
from ...peer.agent_calls import NODE_CALLER, AgentPeerCalls
from ...peer.host_status import HostStatusPeer

_log = logging.getLogger(__name__)
_RAW_JSON = TypeAdapter(object)


def spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def _directory_match(row: AgentDirectoryRow, query: str, before_alias: int | None) -> bool:
    if before_alias is not None and (row.alias is None or row.alias >= before_alias):
        return False
    return not query or query in (row.uuid, str(row.alias)) or query in (row.label or "").lower()


def collect_agents_page(
    *,
    open_db: Callable[[], AbstractContextManager[Connection]],
    store: ExternalAgentStore,
    provider_roster: Mapping[UUID, Harness],
    managed_births: Mapping[UUID, ManagedBirthFacts],
    cluster_alias_for: Callable[[UUID], int | None],
    labels: Callable[[Sequence[UUID]], Mapping[UUID, str | None]],
    configured_display: Mapping[UUID, bool],
    display_to_user: bool | None,
    query: str | None,
    before_alias: int | None,
    limit: int,
) -> AgentDirectoryRead:
    shown = labels(tuple(provider_roster))
    roster = {
        str(uid): (
            AgentDirectoryRow(uuid=str(uid), alias=cluster_alias_for(uid), label=shown[uid]),
            managed_births[uid].display_to_user
            if uid in managed_births
            else configured_display.get(uid, True),
        )
        for uid in provider_roster
    }
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_uuid not in roster:
                roster[summary.agent_uuid] = (
                    AgentDirectoryRow(
                        uuid=summary.agent_uuid, alias=summary.agent_id, label=summary.name
                    ),
                    summary.display_to_user,
                )
        for ext in store.list_agents(conn):
            roster[ext.uuid] = (
                AgentDirectoryRow(uuid=ext.uuid, alias=ext.alias, label=ext.label),
                ext.metadata.get("display_to_user") is not False,
            )
    needle = (query or "").strip().lower()
    rows = [
        row
        for row, visible in roster.values()
        if (display_to_user is None or visible is display_to_user)
        and _directory_match(row, needle, before_alias)
    ]
    rows.sort(key=lambda row: (row.alias or 0, row.uuid), reverse=True)
    page = tuple(rows[:limit])
    next_cursor = page[-1].alias if len(rows) > limit else None
    return AgentDirectoryRead(agents=page, next_cursor=next_cursor, total=len(rows))


def memory_read_safe(memory_root: Path | None, raw_path: str) -> dict[str, object]:
    cleaned = raw_path.strip()
    if not cleaned or cleaned.startswith(("/", "~")) or "\\" in cleaned:
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    if memory_root is None:
        raise LookupError("Shared memory vault is not configured on this host")
    root = memory_root.resolve()
    candidate = root / posix
    if candidate.is_symlink():
        raise PermissionError("memory_read refuses symlinked paths outside the vault")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise LookupError(f"Memory note not found: {posix.as_posix()}") from None
    if not resolved.is_relative_to(root):
        raise PermissionError("memory_read path traverses outside the shared memory vault")
    if not resolved.is_file():
        raise LookupError(f"Memory note is not a file: {posix.as_posix()}")
    content = resolved.read_text(encoding="utf-8")
    return {
        "path": resolved.relative_to(root).as_posix(),
        "content": content,
        "size_bytes": len(content.encode("utf-8")),
    }


async def list_machines_snapshot(
    *,
    writes: HostLocalWrites,
    open_db: Callable[[], AbstractContextManager[Connection]],
    local_node: str,
    available_harnesses: tuple[str, ...],
    peer_status: HostStatusPeer | None,
) -> list[dict[str, object]]:
    def _read() -> tuple[list[str], dict[str, bool], dict[str, set[str]]]:
        trust = writes.read_membership_snapshot()
        nodes = sorted(
            {key.node_id for key in trust.revision.keys if key.node_id not in trust.revoked}
        )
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
    out: list[dict[str, object]] = []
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


async def cluster_get_status(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    read_running: Callable[[UUID], int | None],
    agent_calls: AgentPeerCalls | None,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> Literal["running", "idling"]:
    if host_node == local_node or host_node is None:
        running = await asyncio.to_thread(read_running, cluster_uuid)
        return "running" if running is not None else "idling"
    if agent_calls is not None:
        res = await agent_calls.call(
            NODE_CALLER, cluster_uuid, ReadAgentStatus(target=cluster_uuid)
        )
        if isinstance(res, AgentStatusRead):
            return res.status
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_uuid == str(cluster_uuid):
                return "running" if summary.status == "running" else "idling"
    raise RuntimeError(f"Cannot query remote status on {host_node}: peer agent calls unavailable")


async def cluster_get_last_message(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    turns: HostTurnExecutor,
    agent_calls: AgentPeerCalls | None,
) -> str | None:
    if host_node == local_node or host_node is None:
        return await turns.read_latest_reply(cluster_uuid, authorize=lambda _trust, _state: None)
    if agent_calls is not None:
        res = await agent_calls.call(
            NODE_CALLER, cluster_uuid, ReadAgentLastMessage(target=cluster_uuid)
        )
        if isinstance(res, AgentLastMessageRead):
            return res.text
    raise RuntimeError(
        f"Cannot read remote last message on {host_node}: peer agent calls unavailable"
    )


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
    ) -> Awaitable[dict[str, object]]: ...


def _resolve_send_route(
    writes: HostLocalWrites,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
) -> tuple[str | None, bool]:
    """The target's host, and whether this node read it from its own registry."""
    target_node = host_node
    try:
        _, place, _ = writes.read_route_snapshot(cluster_uuid)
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
) -> int:
    accepted = writes.accept(
        InboundRequest(
            cluster_uuid,
            OriginPrincipal(principal),
            OperationKey(op_key),
            "chat",
            content,
            payload_json,
        )
    )
    return accepted.receipt.inbox_id


async def cluster_send_message(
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
        )
        inbox_id = res.get("inbox_id")
        return inbox_id if isinstance(inbox_id, int) and not isinstance(inbox_id, bool) else None
    raise RuntimeError(
        f"Cannot route message to remote host {target_node}: peer delivery unavailable"
    )


async def cluster_spawn_agent(
    *,
    births: ManagedBirthService,
    params: Mapping[str, object],
    spawner_uuid: UUID,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    agent_calls: AgentPeerCalls | None,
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
    target_machine = births.resolve_machine(request.machine)
    if target_machine == local_node:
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
        alias = await agent_calls.spawn_remote_external(spawner_uuid, target_machine, request)
        child_uuid = await asyncio.to_thread(births.lookup, alias)
        return {
            "alias": alias,
            "uuid": None if child_uuid is None else str(child_uuid),
            "harness": None if request.harness is None else request.harness.value,
            "model": request.model,
            "machine": target_machine,
            **({"fork_from": fork_from} if fork_from is not None else {}),
        }
    raise RuntimeError(f"Remote spawn on {target_machine} requires peer agent calls on this host")


async def cluster_interrupt_agent(
    *,
    writes: HostLocalWrites,
    turns: HostTurnExecutor,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    alias: int | None,
    read_running: Callable[[UUID], int | None],
    allocate_op_key: Callable[[], str],
    agent_calls: AgentPeerCalls | None,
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
                    authorize=lambda _trust, _state: None,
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
