from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath
from sqlite3 import Connection
from typing import Protocol, TypeGuard
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.host_sdk import (
    AgentLastMessageRead,
    AgentStatusRead,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict, is_object_list
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_memory_search import (
    SemanticMemory,
    semantic_search,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor

from ..birth import ManagedBirthService
from ..config import ManagedBirthFacts
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleRecord,
    ExternalScheduleStore,
    read_all_peer_cursors,
    read_cluster_agent_summaries,
)
from ..peer.agent_calls import AgentPeerCalls
from ..peer.host_status import HostStatusPeer

_log = logging.getLogger(__name__)
_RAW_JSON = TypeAdapter(object)


def spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def _is_int_alias(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _matches_query(row: Mapping[str, object], lowered_query: str) -> bool:
    for key in ("alias", "uuid", "label", "client_name"):
        val = row.get(key)
        if val is not None and lowered_query in str(val).lower():
            return True
    return False


def _row_matches_filters(
    row: Mapping[str, object],
    *,
    display_to_user: bool | None,
    lowered_query: str | None,
    exact_fields: tuple[tuple[str, str | None], ...],
    before_alias: int | None,
) -> bool:
    if (
        display_to_user is not None
        and bool(row.get("display_to_user", True)) is not display_to_user
    ):
        return False
    for field_name, expected in exact_fields:
        if expected is not None and row.get(field_name) != expected:
            return False
    row_alias = row.get("alias")
    if before_alias is not None and (not _is_int_alias(row_alias) or row_alias >= before_alias):
        return False
    return lowered_query is None or _matches_query(row, lowered_query)


def _agent_sort_key(row: Mapping[str, object]) -> tuple[bool, int, str]:
    alias_val = row.get("alias")
    if _is_int_alias(alias_val):
        return (True, alias_val, str(row.get("uuid") or ""))
    return (False, 0, str(row.get("uuid") or ""))


def filter_and_paginate_agents(
    rows: list[dict[str, object]],
    *,
    display_to_user: bool | None = None,
    query: str | None = None,
    kind: str | None = None,
    host: str | None = None,
    harness: str | None = None,
    status: str | None = None,
    before_alias: int | None = None,
    limit: int = 100,
) -> dict[str, object]:
    lowered_query = None if query is None or not query.strip() else query.strip().lower()
    exact_fields = (("kind", kind), ("host", host), ("harness", harness), ("status", status))
    filtered = [
        row
        for row in rows
        if _row_matches_filters(
            row,
            display_to_user=display_to_user,
            lowered_query=lowered_query,
            exact_fields=exact_fields,
            before_alias=before_alias,
        )
    ]
    filtered.sort(key=_agent_sort_key, reverse=True)
    total = len(filtered)
    page = filtered[:limit]
    last_alias = page[-1].get("alias") if total > limit and page else None
    next_cursor = last_alias if _is_int_alias(last_alias) else None
    return {"agents": page, "next_cursor": next_cursor, "total": total}


def collect_agents_page(
    *,
    open_db: Callable[[], AbstractContextManager[Connection]],
    store: ExternalAgentStore,
    provider_roster: Mapping[UUID, Harness],
    managed_births: Mapping[UUID, ManagedBirthFacts],
    local_node: str,
    cluster_alias_for: Callable[[UUID], int | None],
    is_cluster_running: Callable[[UUID], bool],
    configured_labels: Mapping[UUID, str | None] | None = None,
    configured_display: Mapping[UUID, bool] | None = None,
    display_to_user: bool | None = None,
    query: str | None = None,
    kind: str | None = None,
    host: str | None = None,
    harness: str | None = None,
    status: str | None = None,
    before_alias: int | None = None,
    limit: int = 100,
) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    seen_uuids: set[str] = set()
    for agent_uuid, agent_harness in provider_roster.items():
        alias = cluster_alias_for(agent_uuid)
        running = is_cluster_running(agent_uuid)
        uid_str = str(agent_uuid)
        seen_uuids.add(uid_str)
        birth = managed_births.get(agent_uuid)
        cfg_label = None if configured_labels is None else configured_labels.get(agent_uuid)
        label = birth.label if (birth is not None and birth.label) else cfg_label
        cfg_disp = True if configured_display is None else configured_display.get(agent_uuid, True)
        rows.append(
            {
                "kind": "cluster",
                "alias": alias,
                "uuid": uid_str,
                "label": label,
                "harness": agent_harness.value,
                "host": local_node,
                "status": "running" if running else "idling",
                "display_to_user": cfg_disp if birth is None else birth.display_to_user,
            }
        )
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_uuid in seen_uuids:
                continue
            seen_uuids.add(summary.agent_uuid)
            norm_status = "idling" if summary.status == "idle" else summary.status
            rows.append(
                {
                    "kind": "cluster",
                    "alias": summary.agent_id,
                    "uuid": summary.agent_uuid,
                    "label": summary.name,
                    "harness": summary.harness,
                    "model": summary.model,
                    "host": summary.host,
                    "status": norm_status,
                    "display_to_user": summary.display_to_user,
                }
            )
        for ext in store.list_agents(conn):
            rows.append(
                {
                    "kind": "external",
                    "alias": ext.alias,
                    "uuid": ext.uuid,
                    "client_name": ext.client_name,
                    "label": ext.label,
                    "harness": ext.harness,
                    "host": ext.connected_host,
                    "status": ext.status,
                    "last_seen_at": ext.last_seen_at,
                    "chat_view": store.read_chat_view(conn, ext.uuid).model_dump(mode="json"),
                    "display_to_user": bool(ext.metadata.get("display_to_user", True)),
                }
            )
    return filter_and_paginate_agents(
        rows,
        display_to_user=display_to_user,
        query=query,
        kind=kind,
        host=host,
        harness=harness,
        status=status,
        before_alias=before_alias,
        limit=limit,
    )


def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        line_s = line.strip()
        if line_s.startswith("# "):
            return line_s[2:].strip() or fallback
    return fallback


def _extract_snippet(text: str, lower_text: str, stripped: str, terms: list[str]) -> str:
    idx = lower_text.find(stripped)
    if idx < 0:
        idx = next((pos for term in terms if (pos := lower_text.find(term)) >= 0), -1)
    if idx < 0:
        return text[:240].strip()
    return text[max(0, idx - 60) : min(len(text), idx + 180)].strip()


def _score_memory_file(
    root: Path, candidate: Path, stripped: str, terms: list[str]
) -> tuple[float, str, dict[str, object]] | None:
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
        rel_path = resolved.relative_to(root).as_posix()
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lower_text, lower_path = text.lower(), rel_path.lower()
    score = (5.0 if stripped in lower_text else 0.0) + (4.0 if stripped in lower_path else 0.0)
    score += sum(
        (2.0 if t in lower_text else 0.0) + (3.0 if t in lower_path else 0.0) for t in terms
    )
    if score <= 0.0:
        return None
    hit: dict[str, object] = {
        "path": rel_path,
        "title": _extract_markdown_title(text, resolved.stem),
        "score": score,
        "snippet": _extract_snippet(text, lower_text, stripped, terms),
    }
    return (score, rel_path, hit)


def memory_search_local(
    memory_root: Path | None, query: str, *, k: int = 5
) -> list[dict[str, object]]:
    if memory_root is None or not memory_root.is_dir():
        return []
    root = memory_root.resolve()
    stripped = query.strip().lower()
    if not stripped:
        return []
    terms = [term for term in stripped.split() if term]
    scored = [
        item
        for candidate in sorted(root.rglob("*.md"))
        if (item := _score_memory_file(root, candidate, stripped, terms)) is not None
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:k]]


async def memory_search(
    memory_root: Path | None,
    memory_search_uri: str | None,
    query: str,
    *,
    k: int = 5,
    http_client: httpx.AsyncClient | None = None,
    semantic: SemanticMemory | None = None,
) -> list[dict[str, object]]:
    if semantic is not None:
        ranked = await semantic_search(semantic, memory_root, query, k=k)
        if ranked is not None:
            return ranked
    if memory_search_uri:
        url = f"{memory_search_uri.rstrip('/')}/search"
        try:
            if http_client is not None:
                resp = await http_client.post(url, json={"query": query, "k": k})
            else:
                async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                    resp = await client.post(url, json={"query": query, "k": k})
            if resp.status_code == 200:
                parsed = _RAW_JSON.validate_json(resp.content)
                if is_object_dict(parsed):
                    raw_items = parsed.get("results")
                    if raw_items is None:
                        raw_items = parsed.get("hits")
                    if is_object_list(raw_items):
                        return [dict(entry) for entry in raw_items[:k] if is_object_dict(entry)]
        except (httpx.HTTPError, OSError, ValueError) as exc:
            _log.debug("Memory search service fallback to local scan: %s", type(exc).__name__)
    return await asyncio.to_thread(memory_search_local, memory_root, query, k=k)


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
    alias: int | None,
    read_running: Callable[[UUID], tuple[int, int] | None],
    agent_calls: AgentPeerCalls | None,
    local_anchor: UUID | None,
    open_db: Callable[[], AbstractContextManager[Connection]],
) -> dict[str, object]:
    if host_node == local_node or host_node is None:
        running = await asyncio.to_thread(read_running, cluster_uuid)
        return {
            "kind": "cluster",
            "alias": alias,
            "uuid": str(cluster_uuid),
            "host": local_node,
            "status": "running" if running is not None else "idling",
        }
    if agent_calls is not None and local_anchor is not None:
        res = await agent_calls.call(
            local_anchor, cluster_uuid, ReadAgentStatus(target=alias or 1), lambda _c, _g: None
        )
        if isinstance(res, AgentStatusRead):
            return {
                "kind": "cluster",
                "alias": alias,
                "uuid": str(cluster_uuid),
                "host": host_node,
                "status": res.status,
            }
    with open_db() as conn:
        for summary in read_cluster_agent_summaries(conn):
            if summary.agent_uuid == str(cluster_uuid):
                return {
                    "kind": "cluster",
                    "alias": alias or summary.agent_id,
                    "uuid": str(cluster_uuid),
                    "host": host_node,
                    "status": "idling" if summary.status == "idle" else summary.status,
                }
    raise RuntimeError(f"Cannot query remote status on {host_node}: peer agent calls unavailable")


async def cluster_get_last_message(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    alias: int | None,
    turns: HostTurnExecutor,
    agent_calls: AgentPeerCalls | None,
    local_anchor: UUID | None,
) -> dict[str, object]:
    if host_node == local_node or host_node is None:
        text = await turns.read_latest_reply(cluster_uuid, authorize=lambda _trust, _state: None)
        return {
            "kind": "cluster",
            "alias": alias,
            "uuid": str(cluster_uuid),
            "host": local_node,
            "text": text,
        }
    if agent_calls is not None and local_anchor is not None:
        res = await agent_calls.call(
            local_anchor,
            cluster_uuid,
            ReadAgentLastMessage(target=alias or 1),
            lambda _c, _g: None,
        )
        if isinstance(res, AgentLastMessageRead):
            return {
                "kind": "cluster",
                "alias": alias,
                "uuid": str(cluster_uuid),
                "host": host_node,
                "text": res.text,
            }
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
) -> tuple[str | None, int | None]:
    target_node = host_node
    generation: int | None = None
    try:
        _, place, _ = writes.read_route_snapshot(cluster_uuid)
        target_node = place.host_node
        generation = place.generation
    except NotCurrentHostError:
        if target_node is None or target_node == local_node:
            raise
    return target_node, generation


def _accept_local_cluster_message(
    writes: HostLocalWrites,
    cluster_uuid: UUID,
    generation: int,
    *,
    principal: str,
    op_key: str,
    content: str,
    payload_json: str | None,
) -> int:
    accepted = writes.accept(
        InboundRequest(
            cluster_uuid,
            generation,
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
    delivery: AgentMessageDelivery | None,
    local_anchor: UUID | None,
    local_node: str,
    cluster_uuid: UUID,
    host_node: str | None = None,
    alias: int | None,
    principal: str,
    op_key: str,
    content: str,
    payload_json: str | None = None,
) -> dict[str, object]:
    target_node, generation = await asyncio.to_thread(
        _resolve_send_route, writes, cluster_uuid, host_node, local_node
    )
    if target_node == local_node and generation is not None:
        inbox_id = await asyncio.to_thread(
            _accept_local_cluster_message,
            writes,
            cluster_uuid,
            generation,
            principal=principal,
            op_key=op_key,
            content=content,
            payload_json=payload_json,
        )
        return {
            "delivered": True,
            "kind": "cluster",
            "host": local_node,
            "agent_alias": alias,
            "agent_uuid": str(cluster_uuid),
            "inbox_id": inbox_id,
        }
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
        return {
            "delivered": True,
            "queued": False,
            "kind": "cluster",
            "host": target_node,
            "agent_alias": alias,
            "agent_uuid": str(cluster_uuid),
            "inbox_id": res.get("inbox_id"),
        }
    if delivery is not None and local_anchor is not None:
        queued = await asyncio.to_thread(
            delivery.enqueue,
            local_anchor,
            cluster_uuid,
            OperationKey(op_key),
            content,
            kind="chat",
        )
        return {
            "delivered": True,
            "queued": queued.receipt is None,
            "kind": "cluster",
            "host": target_node,
            "agent_alias": alias,
            "agent_uuid": str(cluster_uuid),
            "inbox_id": None if queued.receipt is None else queued.receipt.inbox_id,
        }
    raise RuntimeError(
        f"Cannot route message to remote host {target_node}: peer delivery unavailable"
    )


def _known_spawner(spawner: ExternalAgentRecord | None) -> UUID:
    if spawner is None:
        raise LookupError("Unknown spawning external agent")
    return UUID(spawner.uuid)


async def cluster_spawn_agent(
    *,
    births: ManagedBirthService,
    params: Mapping[str, object],
    spawner: ExternalAgentRecord | None,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    agent_calls: AgentPeerCalls | None,
    cluster_alias_for: Callable[[UUID], int | None],
    resolve_fork_parent: Callable[[int | str], UUID],
) -> dict[str, object]:
    spawner_uuid = _known_spawner(spawner)
    local_anchor = next(iter(provider_roster), None)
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
    if agent_calls is not None and local_anchor is not None:
        alias = await agent_calls.spawn_remote(
            local_anchor,
            cluster_alias_for(local_anchor),
            target_machine,
            request,
            lambda _conn, _gen: None,
        )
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
    read_running: Callable[[UUID], tuple[int, int] | None],
    allocate_op_key: Callable[[], str],
    agent_calls: AgentPeerCalls | None,
    local_anchor: UUID | None,
    message: str | None,
    operation_key: str | None,
) -> dict[str, object]:
    if host_node == local_node or host_node is None:
        running = await asyncio.to_thread(read_running, cluster_uuid)
        if message is not None and message.strip():
            op_key = operation_key or allocate_op_key()
            digest = sha256(op_key.encode()).hexdigest()

            def _interrupt_local() -> tuple[bool, int | None]:
                _, place, _ = writes.read_route_snapshot(cluster_uuid)
                req = InboundRequest(
                    cluster_uuid,
                    place.generation,
                    OriginPrincipal("external:mcp"),
                    OperationKey(f"ext-interrupt:{digest}"),
                    "chat",
                    message,
                )
                stopped, record = turns.interrupt_with_reason(
                    req,
                    selected=None if running is None else running[0],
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
        inbox_id, generation = running
        _ = await asyncio.to_thread(
            lambda: turns.request_cancel(cluster_uuid, inbox_id, generation=generation)
        )
        return {"agent_uuid": str(cluster_uuid), "interrupted": True, "inbox_id": inbox_id}

    if agent_calls is not None and local_anchor is not None:
        reason = (
            message.strip()
            if message is not None and message.strip()
            else "Interrupted by external MCP agent"
        )
        res = await agent_calls.call(
            local_anchor,
            cluster_uuid,
            InterruptAgent(target=alias or 1, message=reason, operation_key=operation_key),
            lambda _conn, _gen: None,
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


async def run_schedule_loop_once(
    *,
    open_db: Callable[[], AbstractContextManager[Connection]],
    schedule_store: ExternalScheduleStore,
    clock: Callable[[], datetime],
    send_message: Callable[..., Awaitable[object]],
) -> None:
    def _claim() -> list[tuple[ExternalScheduleRecord, str]]:
        with open_db() as conn:
            return schedule_store.claim_due_schedules(conn, now=clock())

    due = await asyncio.to_thread(_claim)
    for rec, fired_slot in due:
        try:
            _ = await send_message(
                rec.target_agent_uuid,
                rec.message,
                from_agent_uuid=rec.creator_agent_uuid,
                operation_key=f"ext-sched:{rec.id}:{fired_slot}",
            )
        except Exception as exc:
            _log.warning("External schedule %s delivery failed: %s", rec.id, exc)

            def _err(sched_id: int = rec.id, msg: str = str(exc)) -> None:
                with open_db() as conn:
                    _ = schedule_store.record_dispatch_result(
                        conn, sched_id, last_error=msg, now=clock()
                    )

            try:
                await asyncio.to_thread(_err)
            except Exception:
                _log.warning("External schedule %s error recording failed", rec.id, exc_info=True)
