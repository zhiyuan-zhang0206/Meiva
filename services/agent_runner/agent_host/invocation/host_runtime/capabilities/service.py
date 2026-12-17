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
from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import httpx

from base.agents.incarnation.host_capability_wire import BornAncestor
from base.api_contracts.memory_search import MemorySearchPurpose
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScheduleRow,
)

from ..config import ManagedBirthFacts
from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    append_sync_event,
)
from .decisions import ScheduleSpec, require_local_machine, schedule_target
from .memory import SemanticMemory, search_memory, semantic_search
from .reads import ancestor_path, memory_fetch_count
from .schedule_rows import new_message_schedule, schedule_wire


# meiva:note
# How the service reaches the host's agents: resolving a target an agent named and the agent
# number of a cluster agent. The `/mcp` bridge owns that routing.
@dataclass(frozen=True, slots=True)
class CapabilityRouting:
    resolve_target: Callable[[int | str], ExternalAgentRecord | UUID | None]
    alias_for: Callable[[UUID], int | None]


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
        engine: HostScheduleEngine,
        default_timezone: str | None,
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
        self._engine = engine
        self._default_timezone = default_timezone
        self._routing = routing
        self._memory = memory
        self._births = births
        self._local_agents = local_agents

    # meiva:note
    # An agent's schedule is stored in its own `agent.db` and delivers a message from the agent.
    # A caller with no `agent.db` (an `/mcp` identity) creates a node schedule, which delivers as
    # `machine-schedule:<node>` and so only reaches an agent this host runs.
    async def create_schedule(
        self, spec: ScheduleSpec, *, creator: UUID | None, external: str | None = None
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            require_local_machine(spec, self._local_node)
            target = self._target_agent(
                schedule_target(spec, creator), node_schedule=creator is None
            )
            created_by = (
                f"agent:{creator}"
                if creator is not None
                else None
                if external is None
                else f"external:{external}"
            )
            new = new_message_schedule(
                spec,
                target=target,
                created_by=created_by,
                now=self._clock(),
                default_timezone=self._default_timezone,
            )
            return self._wire(self._engine.create(creator, new), creator)

        return await asyncio.to_thread(run)

    def _wire(
        self, row: ScheduleRow, owner: UUID | None, *, removed: bool = False
    ) -> dict[str, object]:
        return schedule_wire(
            row,
            owner=owner,
            node=self._local_node,
            alias_for=self._routing.alias_for,
            removed=removed,
        )

    def _target_agent(self, target: int | str, *, node_schedule: bool) -> UUID:
        resolved = self._routing.resolve_target(target)
        if resolved is None:
            raise LookupError(f"Unknown target agent: {target}")
        if not isinstance(resolved, UUID):
            raise ValueError(  # noqa: TRY004 - a refused request, not a type fault
                "an external agent cannot be the target of a schedule"
            )
        if node_schedule and resolved not in self._local_agents:
            raise ValueError("a node schedule only reaches an agent this host runs")
        return resolved

    async def list_schedules(self, caller: UUID | None) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            rows, _ = self._engine.snapshot(caller)
            return [self._wire(row, caller) for row in rows]

        return await asyncio.to_thread(run)

    async def get_schedule(self, schedule_id: int, caller: UUID | None) -> dict[str, object]:
        return await asyncio.to_thread(
            lambda: self._wire(self._engine.read(caller, schedule_id), caller)
        )

    # meiva:note
    # `cancel` removes the row and answers with it as it was, marked cancelled; `run_now`
    # delivers the schedule once without moving its next fire.
    async def manage_schedule(
        self, schedule_id: int, action: str, *, caller: UUID | None
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            engine = self._engine
            match action:
                case "enable" | "disable":
                    row = engine.set_enabled(caller, schedule_id, enabled=action == "enable")
                    return {**self._wire(row, caller), "action": action}
                case "cancel":
                    row = engine.read(caller, schedule_id)
                    engine.delete(caller, schedule_id)
                    return {**self._wire(row, caller, removed=True), "action": action}
                case "run_now":
                    return {
                        **self._wire(engine.run_now(caller, schedule_id), caller),
                        "action": action,
                    }
                case _:
                    raise ValueError(
                        f"schedule action must be enable, disable, cancel or run_now: {action!r}"
                    )

        return await asyncio.to_thread(run)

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
