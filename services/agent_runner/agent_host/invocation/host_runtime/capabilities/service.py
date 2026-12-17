# meiva:note
# `HostCapabilityService`: the one owner of the host capabilities an agent reaches whichever
# transport it speaks. An agent the host runs calls it through the Unix-socket SDK
# (`HostSDKServer`, adapted by `sdk_routes.py`); an external agent calls it through its `/mcp`
# tools (`HostExternalMcpBridge`). It writes and manages the host's schedules, sets an external
# agent's label, searches the shared memory pool through the memory-search sidecar and reads the
# birth chain above an agent. The decisions are `decisions.py` and `reads.py`; this shell reads the stores and
# runs the effects with the handles a root passed in.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import httpx

from base.agents.incarnation.host_capability_wire import BornAncestor
from base.api_contracts.memory_search import MemorySearchPurpose

from ..config import ManagedBirthFacts
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleRecord,
    ExternalScheduleStore,
    append_sync_event,
)
from .decisions import ScheduleSpec, schedule_machine, schedule_target
from .memory import SemanticMemory, search_memory, semantic_search
from .reads import ancestor_path, memory_fetch_count

type ScheduleSend = Callable[..., Awaitable[dict[str, object]]]


# meiva:note
# How the service reaches the host's agents: resolving a target an agent named, the agent number
# of a cluster agent, the read-only schedules the host runs for its own agents and machine, and
# delivering a message (the `run_now` of a schedule). The `/mcp` bridge owns that routing.
@dataclass(frozen=True, slots=True)
class CapabilityRouting:
    resolve_target: Callable[[int | str], ExternalAgentRecord | UUID | None]
    alias_for: Callable[[UUID], int | None]
    local_schedules: Callable[[], list[dict[str, object]]]
    send_message: ScheduleSend


# meiva:note
# Where shared memory lives and how to reach the memory-search sidecar: the pool root, the
# sidecar's text-search address, and the embedding-space target of semantic search.
@dataclass(frozen=True, slots=True)
class MemoryAccess:
    root: Path | None
    search_uri: str | None = None
    semantic: SemanticMemory | None = None
    http_client: httpx.AsyncClient | None = None


def update_external_label(
    conn: Connection, store: ExternalAgentStore, agent_uuid: str, label: str, now: str
) -> ExternalAgentRecord:
    if label != "":
        return store.update_label(conn, agent_uuid=agent_uuid, label=label, now=now)
    _ = conn.execute(
        "UPDATE external_agents SET label = '', last_seen_at = ? WHERE uuid = ?",
        (now, agent_uuid),
    )
    updated = store.get_by_uuid(conn, agent_uuid)
    if updated is None:
        raise RuntimeError("External agent disappeared after label clear")
    _ = append_sync_event(
        conn,
        kind="external_agent",
        entity_key=updated.uuid,
        payload={
            "alias": updated.alias,
            "uuid": updated.uuid,
            "client_name": updated.client_name,
            "label": updated.label,
            "harness": updated.harness,
            "connected_host": updated.connected_host,
            "status": updated.status,
            "last_seen_at": updated.last_seen_at,
            "created_at": updated.created_at,
            "metadata_json": json.dumps(updated.metadata, separators=(",", ":")),
        },
        updated_at=now,
        compact_entity=True,
    )
    return updated


class HostCapabilityService:
    def __init__(
        self,
        *,
        open_db: Callable[..., AbstractContextManager[Connection]],
        clock: Callable[[], datetime],
        now_iso: Callable[[], str],
        local_node: str,
        agents: ExternalAgentStore,
        schedules: ExternalScheduleStore,
        routing: CapabilityRouting,
        memory: MemoryAccess,
        births: Mapping[UUID, ManagedBirthFacts],
        local_agents: Collection[UUID],
    ) -> None:
        self._open_db = open_db
        self._clock = clock
        self._now_iso = now_iso
        self._local_node = local_node
        self._agents = agents
        self._schedules = schedules
        self._routing = routing
        self._memory = memory
        self._births = births
        self._local_agents = local_agents

    async def create_schedule(
        self, spec: ScheduleSpec, *, creator: UUID | None
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            target = schedule_target(spec, creator)
            target_uuid, target_alias = self._resolve_agent(target)
            creator_alias = None if creator is None else self._routing.alias_for(creator)
            with self._open_db() as conn:
                rec = self._schedules.create_schedule(
                    conn,
                    name=spec.name,
                    description=spec.description,
                    trigger_kind=spec.trigger_kind,
                    target_agent_uuid=target_uuid,
                    target_alias=target_alias,
                    creator_agent_uuid=None if creator is None else str(creator),
                    creator_alias=creator_alias,
                    message=spec.message,
                    run_at=spec.run_at,
                    cron_expr=spec.cron_expr,
                    interval_seconds=spec.interval_seconds,
                    timezone=spec.timezone,
                    timeout_seconds=spec.timeout_seconds,
                    enabled=spec.enabled,
                    machine=schedule_machine(spec, self._local_node),
                    now=self._clock(),
                )
            return rec.to_wire()

        return await asyncio.to_thread(run)

    def _resolve_agent(self, target: int | str) -> tuple[str, int | None]:
        resolved = self._routing.resolve_target(target)
        if isinstance(resolved, ExternalAgentRecord):
            return resolved.uuid, resolved.alias
        if isinstance(resolved, UUID):
            return str(resolved), self._routing.alias_for(resolved)
        raise LookupError(f"Unknown target agent: {target}")

    def _update_schedule(self, schedule_id: int, action: str) -> ExternalScheduleRecord:
        with self._open_db() as conn:
            rec = self._schedules.get_schedule(conn, schedule_id)
            if rec is None:
                for row in self._routing.local_schedules():
                    if row.get("id") == schedule_id:
                        kind = "machine" if row.get("source") == "machine" else "local agent"
                        raise PermissionError(
                            f"Schedule {schedule_id} is a read-only {kind} schedule"
                        )
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            return self._schedules.manage_schedule(conn, schedule_id, action, now=self._clock())

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]:
        rec = await asyncio.to_thread(self._update_schedule, schedule_id, action)
        if action != "run_now":
            return {**rec.to_wire(), "action": action}
        try:
            delivery = await self._routing.send_message(
                rec.target_agent_uuid,
                rec.message,
                from_agent_uuid=rec.creator_agent_uuid,
                operation_key=f"ext-sched-now:{rec.id}:{self._now_iso()}",
            )
        except Exception as exc:
            err_msg = str(exc)

            def mark_error() -> ExternalScheduleRecord:
                with self._open_db() as conn:
                    return self._schedules.record_dispatch_result(
                        conn, rec.id, last_error=err_msg, now=self._clock()
                    )

            _ = await asyncio.to_thread(mark_error)
            raise
        return {**rec.to_wire(), "action": "run_now", "delivery": delivery}

    async def set_label(self, agent_uuid: str, label: str) -> ExternalAgentRecord:
        def run() -> ExternalAgentRecord:
            with self._open_db() as conn:
                ext = self._agents.get_by_uuid(conn, agent_uuid)
                if ext is None:
                    raise LookupError(f"Unknown external agent UUID: {agent_uuid}")
                return update_external_label(conn, self._agents, ext.uuid, label, self._now_iso())

        return await asyncio.to_thread(run)

    # meiva:note
    # A search of the shared memory pool. `search` (an agent's own query) answers from the
    # memory-search sidecar and falls back to the local Markdown scan; `recall` (the
    # conversation as the query) answers only from semantic search, whose scores are similarity,
    # so a recall threshold never meets the scan's unbounded term counts. Excluded pool paths
    # are left out of the answer; `deadline_s` bounds the whole search.
    async def memory_search(
        self,
        query: str,
        *,
        k: int,
        purpose: MemorySearchPurpose = "search",
        exclude: Collection[str] = (),
        deadline_s: float | None = None,
    ) -> list[dict[str, object]]:
        fetch = memory_fetch_count(k, exclude)
        memory = self._memory
        if purpose == "recall":
            if memory.semantic is None:
                return []
            search = semantic_search(memory.semantic, memory.root, query, k=fetch)
        else:
            search = search_memory(
                memory.root,
                memory.search_uri,
                query,
                k=fetch,
                http_client=memory.http_client,
                semantic=memory.semantic,
            )
        async with asyncio.timeout(deadline_s):
            rows = await search
        return [row for row in rows or () if row.get("path") not in exclude][:k]

    def born_chain(self, agent: UUID) -> tuple[BornAncestor, ...]:
        births = self._births
        parents = {child: facts.parent for child, facts in births.items()}
        ancestors: list[BornAncestor] = []
        for depth, ancestor in enumerate(ancestor_path(agent, parents), start=1):
            alias = self._routing.alias_for(ancestor)
            if alias is None:
                continue
            facts = births.get(ancestor)
            ancestors.append(
                BornAncestor(
                    agent_id=alias,
                    label=None if facts is None else facts.label,
                    machine=self._local_node if ancestor in self._local_agents else None,
                    depth=depth,
                )
            )
        return tuple(ancestors)
