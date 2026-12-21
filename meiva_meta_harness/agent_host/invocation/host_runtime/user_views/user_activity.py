import asyncio
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness, parse_spawner_agent_id
from base.api_contracts.agent_liveness import (
    DerivedLiveness,
    NodeActivityFacts,
    derive_liveness_graph,
    derive_state,
)
from base.api_contracts.conversation.live_chat import (
    ActiveSchedule,
    ChatViewState,
    LiveAgentParent,
    LiveContextUsage,
    LiveHostModel,
    LiveOperations,
    LiveShell,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva.support.host_sdk import ShellSessionRow
from meiva_meta_harness.agent_host.invocation.directory_activity import read_directory_activity
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    bridge_home,
    record_free_home,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    DirectoryFacts,
    ManagedBirthFacts,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    effective_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_chat_view,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import read_schedules
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases

_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}

_SCHEDULE_KINDS = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112

type LiveScheduleWork = Callable[[UUID], tuple[BackgroundItem, ...]]
type _WorkerStamp = tuple[int, int, int, int]
type _CachedWorker = LiveSubagent | None
type _WorkerCacheEntry = tuple[_WorkerStamp, _CachedWorker, AttachedRunStatus | None]
type _LocalGraphKey = (
    UUID | tuple[str, UUID, str] | tuple[str, UUID, int] | tuple[str, UUID, str, int]
)


def _worker_db_stamp(agent_state_dir: Path, agent: UUID) -> _WorkerStamp | None:
    db = agent_state_dir / str(agent) / "agent.db"
    try:
        db_stat = db.stat()
    except OSError:
        return None
    try:
        wal_stat = db.with_name("agent.db-wal").stat()
        wal = (wal_stat.st_mtime_ns, wal_stat.st_size)
    except OSError:
        wal = (0, 0)
    return (db_stat.st_mtime_ns, db_stat.st_size, wal[0], wal[1])


@dataclass(frozen=True, slots=True)
class WorkerIdentity:
    parent: UUID
    alias: int | None
    label: str | None
    display_to_user: bool
    model: str | None
    last_active_at: datetime | None = None


def directory_worker(
    entry: AgentConfig, facts: DirectoryFacts, aliases: LegacyAgentAliases
) -> WorkerIdentity | None:
    if not facts.spawner.startswith("agent:"):
        return None
    parent_alias = parse_spawner_agent_id(facts.spawner)
    parent = None if parent_alias is None else aliases.by_alias.get(parent_alias)
    if parent is None or parent == entry.agent:
        raise ValueError(f"Invalid legacy spawner for agent {entry.agent}")
    return WorkerIdentity(
        parent,
        aliases.by_agent.get(entry.agent),
        facts.label,
        facts.display_to_user,
        entry.model,
        facts.last_active_at,
    )


def managed_worker(facts: ManagedBirthFacts, model: str | None) -> WorkerIdentity | None:
    parent = facts.lineage_parent()
    if parent is None:
        return None
    return WorkerIdentity(parent, facts.alias, facts.label, facts.display_to_user, model)


def registry_parent_links(
    entries: Sequence[AgentConfig], aliases: LegacyAgentAliases | None
) -> dict[UUID, UUID]:
    """Every configured Agent's lineage edge, whether or not the Agent is live.

    An Agent that is deactivated or failed to start leaves the roster, yet its children
    still reach their nearest listed ancestor through its edge.
    """
    parents: dict[UUID, UUID] = {}
    for entry in entries:
        if entry.managed_birth is not None:
            parent = entry.managed_birth.lineage_parent()
        elif entry.directory_facts is not None and aliases is not None:
            worker = directory_worker(entry, entry.directory_facts, aliases)
            parent = None if worker is None else worker.parent
        else:
            parent = None
        if parent is not None:
            parents[entry.agent] = parent
    return parents


@dataclass(frozen=True, slots=True)
class UserActivity:
    writes: HostLocalWrites
    agents: Mapping[UUID, Harness]
    aliases: LegacyAgentAliases | None
    schedule_work: LiveScheduleWork
    models: Mapping[UUID, LiveHostModel]
    workers: Mapping[UUID, WorkerIdentity]
    shell_counts: Callable[[UUID], int] | None = None
    shell_rows: Callable[[UUID], tuple[ShellSessionRow, ...]] | None = None
    birth_labels: Callable[[UUID], str | None] | None = None
    birth_displays: Callable[[UUID], bool] | None = None
    context_usage: Callable[[UUID], ContextUsage | None] | None = None
    read_attached_in_conn: Callable[[UUID, Connection], AttachedRunStatus | None] | None = None
    has_bridge_binding: Callable[[UUID], bool] | None = None
    running_turn_id: Callable[[UUID], str | None] = field(kw_only=True)
    has_workspace: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    _worker_cache: dict[UUID, _WorkerCacheEntry] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _cache_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    async def read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: HostScopeCheck,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveUserAgent | None:
        row = await asyncio.to_thread(
            self._read,
            agent,
            capabilities,
            authorize,
            include_schedules=include_schedules,
            include_shells=include_workers,
        )
        if row is None:
            return None
        harness_items = self.schedule_work(agent) if include_schedules or include_workers else ()
        if include_schedules:
            schedules = _combine_schedules(row.active_schedules, harness_items)
            row = row.model_copy(
                update={
                    "active_schedules": schedules,
                    "has_live_schedule": bool(schedules),
                }
            )
        if include_workers:
            harness_shells = _harness_shells(harness_items, harness=row.harness)
            combined_shells = (*(row.shells or ()), *harness_shells)
            harness_workers = _harness_subagents(harness_items, harness=row.harness, node=row.node)
            has_bg = bool(combined_shells) or any(
                item.kind is BackgroundKind.TURN for item in harness_items
            )
            row = row.model_copy(
                update={
                    "shells": combined_shells or None,
                    "active_shells_count": row.active_shells_count + len(harness_shells),
                    "has_live_background": has_bg,
                    "subagents": harness_workers or None,
                }
            )
            return await self._with_workers(row)
        return row

    async def _with_workers(self, row: LiveUserAgent) -> LiveUserAgent:
        identities = self._descendant_identities((row.agent,))
        own_identity = self.workers.get(row.agent)
        if own_identity is not None:
            identities[row.agent] = own_identity
        workers = await self._read_workers(identities)
        own_worker = workers.pop(row.agent, None)
        derived = _derive_local_row_liveness(row, workers, identities)
        return row.model_copy(
            update={
                "worker_observations": _observations(workers, identities) or None,
                "worker": own_worker,
                "alias": row.alias if own_worker is None else own_worker.alias,
                "working": derived.working,
                "active": derived.active,
                "liveness": derived.state,
                "status": "running" if derived.working else "idling",
                "active_descendants_count": derived.active_descendants_count,
                "active_hidden_descendants_count": derived.active_hidden_descendants_count,
                "active_workers_count": derived.active_hidden_descendants_count,
            }
        )

    async def children(self, *roots: UUID) -> tuple[WorkerObservation, ...]:
        identities = self._descendant_identities(roots)
        return _observations(await self._read_workers(identities), identities)

    async def has_active_descendant(self, root: UUID) -> bool:
        """Return True when any descendant of `root` (visible, hidden, or harness) is active."""
        if any(item.kind is BackgroundKind.AGENT for item in self.schedule_work(root)):
            return True
        identities = self._descendant_identities((root,), include_visible=True)
        if not identities:
            return False
        workers = await self._read_workers(identities)
        nodes = _local_descendant_graph(root, workers, identities)
        return derive_liveness_graph(nodes)[root].active

    async def is_agent_active(self, agent: UUID) -> bool:
        """Return True when `agent` has live schedules, background work, or active descendants."""
        if self.schedule_work(agent):
            return True
        if self._platform_shell_count(agent) > 0:
            return True
        if await asyncio.to_thread(self._has_local_schedule, agent):
            return True
        return await self.has_active_descendant(agent)

    def _has_local_schedule(self, agent: UUID) -> bool:
        if agent not in self.agents:
            return False

        def project(_agent: UUID, conn: Connection, state: AuthorityState) -> bool:
            return state.writable and has_enabled_schedule(conn)

        try:
            rows = tuple(self.writes.read_roster_snapshots((agent,), project))
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return False
        return bool(rows and rows[0])

    def _descendant_identities(
        self, roots: tuple[UUID, ...], *, include_visible: bool = False
    ) -> dict[UUID, WorkerIdentity]:
        children: defaultdict[UUID, dict[UUID, WorkerIdentity]] = defaultdict(dict)
        for agent, identity in tuple(self.workers.items()):
            if include_visible or not identity.display_to_user:
                children[identity.parent][agent] = identity

        found: dict[UUID, WorkerIdentity] = {}
        visited = set(roots)
        pending = list(roots)
        while pending:
            for agent, identity in children.pop(pending.pop(), {}).items():
                if agent not in visited:
                    found[agent] = identity
                    visited.add(agent)
                    pending.append(agent)
        return found

    async def _read_workers(
        self,
        identities: Mapping[UUID, WorkerIdentity],
    ) -> dict[UUID, LiveSubagent]:
        snapshots = await asyncio.to_thread(self._snapshot_workers, identities)
        return {
            worker.agent: _with_harness_activity(worker, self.schedule_work(worker.agent))
            for worker in snapshots
            if worker.agent is not None
        }

    def _snapshot_workers(
        self,
        identities: Mapping[UUID, WorkerIdentity],
    ) -> tuple[LiveSubagent, ...]:
        agents = [agent for agent in identities if agent in self.agents]
        if not agents:
            return ()
        state_dir = self.writes.node.agent_state_dir
        hits, misses = self._partition_cached_workers(agents, state_dir)
        if misses:
            hits.update(self._populate_worker_cache(misses, identities, state_dir))
        return self._collect_worker_results(agents, hits, identities)

    def _partition_cached_workers(
        self, agents: list[UUID], state_dir: Path
    ) -> tuple[
        dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]], dict[UUID, _WorkerStamp]
    ]:
        hits: dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]] = {}
        misses: dict[UUID, _WorkerStamp] = {}
        with self._cache_lock:
            for agent in agents:
                stamp = _worker_db_stamp(state_dir, agent)
                if stamp is None:
                    continue
                cached = self._worker_cache.get(agent)
                if cached is not None and cached[0] == stamp:
                    hits[agent] = (cached[1], cached[2])
                else:
                    misses[agent] = stamp
        return hits, misses

    def _populate_worker_cache(
        self,
        misses: Mapping[UUID, _WorkerStamp],
        identities: Mapping[UUID, WorkerIdentity],
        state_dir: Path,
    ) -> dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
        loaded = self._load_uncached_workers(tuple(misses), identities)
        with self._cache_lock:
            for agent, (entry, attached) in loaded.items():
                stamp = _worker_db_stamp(state_dir, agent) or misses[agent]
                self._worker_cache[agent] = (stamp, entry, attached)
        return loaded

    def _collect_worker_results(
        self,
        agents: list[UUID],
        hits: Mapping[UUID, tuple[_CachedWorker, AttachedRunStatus | None]],
        identities: Mapping[UUID, WorkerIdentity],
    ) -> tuple[LiveSubagent, ...]:
        results: list[LiveSubagent] = []
        for agent in agents:
            entry = hits.get(agent)
            if entry is not None and entry[0] is not None:
                results.append(self._refresh_worker_identity(entry[0], identities[agent], entry[1]))
        return tuple(results)

    def _load_uncached_workers(
        self, agents: tuple[UUID, ...], identities: Mapping[UUID, WorkerIdentity]
    ) -> dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
        loaded: dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]] = {}

        def project(
            agent: UUID, conn: Connection, state: AuthorityState
        ) -> tuple[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
            if not state.writable:
                return agent, (None, None)
            return agent, self._worker(agent, identities[agent], conn)

        try:
            for agent, entry in self.writes.read_roster_snapshots(agents, project):
                loaded[agent] = entry
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return loaded
        return loaded

    def _platform_shell_count(self, agent: UUID) -> int:
        if self.shell_counts is not None:
            return self.shell_counts(agent)
        if self.shell_rows is not None:
            return len(self.shell_rows(agent))
        return 0

    def _foreground_state(
        self, agent: UUID, attached: AttachedRunStatus | None
    ) -> tuple[bool, bool]:
        if attached is not None:
            effective = (
                "unavailable"
                if self.has_bridge_binding is not None and not self.has_bridge_binding(agent)
                else attached
            )
            return effective != "unavailable", effective == "running"
        return True, self.running_turn_id(agent) is not None

    def _refresh_worker_identity(
        self,
        worker: LiveSubagent,
        identity: WorkerIdentity,
        attached: AttachedRunStatus | None,
    ) -> LiveSubagent:
        if worker.agent is None:
            return worker
        shells = self._platform_shell_count(worker.agent)
        alias = None if identity.alias is None else str(identity.alias)
        reachable, working = self._foreground_state(worker.agent, attached)
        status = "running" if working else "idling"
        is_active = working or shells > 0 or worker.active_schedules_count > 0
        liveness = derive_state(reachable=reachable, working=working, active=is_active)
        if (
            worker.status == status
            and worker.working == working
            and worker.active == is_active
            and worker.liveness == liveness
            and worker.active_shells_count == shells
            and worker.model == identity.model
            and worker.alias == alias
            and worker.display_to_user == identity.display_to_user
        ):
            return worker
        return worker.model_copy(
            update={
                "alias": alias,
                "model": identity.model,
                "display_to_user": identity.display_to_user,
                "active_shells_count": shells,
                "status": status,
                "working": working,
                "active": is_active,
                "liveness": liveness,
                "has_live_schedule": worker.active_schedules_count > 0,
                "has_live_background": shells > 0,
            }
        )

    def _worker(
        self, agent: UUID, identity: WorkerIdentity, conn: Connection
    ) -> tuple[LiveSubagent, AttachedRunStatus | None]:
        activity = read_directory_activity(conn)
        last_active = identity.last_active_at
        if activity is not None:
            last_active = activity[1] if last_active is None else max(last_active, activity[1])
        node = self.writes.node.local_node
        platform = None if identity.alias is None else _read_agent_schedules(conn)
        attached = (
            None if self.read_attached_in_conn is None else self.read_attached_in_conn(agent, conn)
        )
        reachable, working = self._foreground_state(agent, attached)
        shells = self._platform_shell_count(agent)
        schedules = len(platform or ())
        is_active = working or shells > 0 or schedules > 0
        return (
            LiveSubagent(
                agent=agent,
                alias=None if identity.alias is None else str(identity.alias),
                label=effective_label(conn, identity.label),
                status="running" if working else "idling",
                harness=self.agents[agent],
                node=node,
                model=identity.model,
                last_active_at=last_active,
                display_to_user=identity.display_to_user,
                active_shells_count=shells,
                active_schedules_count=schedules,
                working=working,
                active=is_active,
                liveness=derive_state(reachable=reachable, working=working, active=is_active),
                has_live_schedule=schedules > 0,
                has_live_background=shells > 0,
            ),
            attached,
        )

    def _read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: HostScopeCheck,
        *,
        include_schedules: bool,
        include_shells: bool = False,
    ) -> LiveUserAgent | None:
        harness = self.agents.get(agent)
        if harness is None:
            return None

        def project(_agent: UUID, conn: Connection, state: AuthorityState) -> LiveUserAgent | None:
            if not state.writable:
                return None
            authorize(state)
            return self._project_activity(
                agent,
                conn,
                harness,
                capabilities,
                include_schedules=include_schedules,
                include_shells=include_shells,
            )

        rows = tuple(self.writes.read_roster_snapshots((agent,), project))
        return rows[0] if rows else None

    def _project_shells(
        self, agent: UUID, *, include_shells: bool
    ) -> tuple[tuple[LiveShell, ...], int]:
        if include_shells and self.shell_rows is not None:
            platform_shells = tuple(_platform_shell(item) for item in self.shell_rows(agent))
            return platform_shells, len(platform_shells)
        return (), self._platform_shell_count(agent)

    def _parent(self, agent: UUID) -> LiveAgentParent | None:
        identity = self.workers.get(agent)
        if identity is None:
            return None
        alias = None if self.aliases is None else self.aliases.by_agent.get(identity.parent)
        return LiveAgentParent(agent=identity.parent, alias=None if alias is None else str(alias))

    def _chat_view_for(
        self, agent: UUID, conn: Connection, capabilities: LiveOperations
    ) -> ChatViewState | None:
        if not _reads_chat_view(capabilities):
            return None
        born_displayed = self.birth_displays is None or self.birth_displays(agent)
        return read_chat_view(conn, born_displayed=born_displayed)

    def _project_activity(
        self,
        agent: UUID,
        conn: Connection,
        harness: Harness,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool = False,
    ) -> LiveUserAgent:
        alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
        node = self.writes.node.local_node
        capabilities = self._effective_capabilities(agent, conn, capabilities)
        attached = (
            None if self.read_attached_in_conn is None else self.read_attached_in_conn(agent, conn)
        )
        reachable, working = self._foreground_state(agent, attached)
        platform_shells, shell_count = self._project_shells(agent, include_shells=include_shells)
        schedules = _read_agent_schedules(conn) if include_schedules and alias is not None else None
        birth = None if self.birth_labels is None else self.birth_labels(agent)
        return LiveUserAgent(
            agent=agent,
            harness=harness,
            node=node,
            capabilities=capabilities,
            status="running" if working else "idling",
            working=working,
            liveness=None if reachable else "unavailable",
            chat_view=self._chat_view_for(agent, conn, capabilities),
            alias=None if alias is None else str(alias),
            label=effective_label(conn, birth),
            parent=self._parent(agent),
            host_model=self.models.get(agent),
            context_usage=self._context_reading(agent),
            active_schedules=schedules,
            has_live_schedule=bool(schedules) if include_schedules else None,
            shells=platform_shells or None,
            active_shells_count=shell_count,
            has_live_background=shell_count > 0 if include_shells else None,
        )

    def _effective_capabilities(
        self, agent: UUID, conn: Connection, capabilities: LiveOperations
    ) -> LiveOperations:
        if record_free_home(conn):
            return capabilities.model_copy(
                update={"stop": False, "attachments": None, "workspace_files": None}
            )
        if not bridge_home(conn):
            return capabilities
        workspace_files = (
            True
            if capabilities.workspace_files
            and (self.has_workspace is None or self.has_workspace(agent))
            else None
        )
        return capabilities.model_copy(
            update={"stop": False, "attachments": True, "workspace_files": workspace_files}
        )

    def _context_reading(self, agent: UUID) -> LiveContextUsage | None:
        if self.context_usage is None:
            return None
        reading = self.context_usage(agent)
        if reading is None:
            return None
        return LiveContextUsage(
            used_tokens=reading.used_tokens, window_tokens=reading.window_tokens
        )


def _reads_chat_view(capabilities: LiveOperations) -> bool:
    return bool(
        capabilities.set_chat_visibility
        or capabilities.advance_chat_seen
        or capabilities.mark_chat_unread
        or capabilities.clear_chat_unread
    )


def _observations(
    workers: Mapping[UUID, LiveSubagent], identities: Mapping[UUID, WorkerIdentity]
) -> tuple[WorkerObservation, ...]:
    return tuple(
        WorkerObservation(parent=identities[agent].parent, worker=worker)
        for agent, worker in workers.items()
    )


def _with_harness_activity(
    worker: LiveSubagent, harness_items: tuple[BackgroundItem, ...]
) -> LiveSubagent:
    active_shells = worker.active_shells_count + sum(
        item.kind is BackgroundKind.COMMAND for item in harness_items
    )
    active_schedules = worker.active_schedules_count + len(
        _combine_schedules(None, harness_items) or ()
    )
    nested = _harness_active_descendants(harness_items)
    has_live_schedule = active_schedules > 0
    has_live_background = active_shells > 0 or any(
        item.kind is BackgroundKind.TURN for item in harness_items
    )
    working = worker.working if worker.working is not None else worker.status == "running"
    reachable = worker.liveness != "unavailable"
    is_active = working or has_live_schedule or has_live_background or nested > 0
    return worker.model_copy(
        update={
            "status": "running" if working else "idling",
            "working": working,
            "active": is_active,
            "liveness": derive_state(reachable=reachable, working=working, active=is_active),
            "has_live_schedule": has_live_schedule,
            "has_live_background": has_live_background,
            "active_shells_count": active_shells,
            "active_schedules_count": active_schedules,
            "active_descendants_count": nested,
            "active_hidden_descendants_count": nested,
            "active_workers_count": nested,
        }
    )


def _harness_active_descendants(harness_items: tuple[BackgroundItem, ...]) -> int:
    return sum(
        1 + item.active_descendants_count
        for item in harness_items
        if item.kind is BackgroundKind.AGENT
    )


def _synthetic_nested_nodes(
    nodes: list[NodeActivityFacts[_LocalGraphKey]],
    *,
    owner: UUID,
    harness_id: str | None,
    count: int,
) -> tuple[_LocalGraphKey, ...]:
    keys: list[_LocalGraphKey] = []
    for index in range(count):
        key: _LocalGraphKey = (
            ("nested", owner, index)
            if harness_id is None
            else ("nested-h", owner, harness_id, index)
        )
        keys.append(key)
        nodes.append(NodeActivityFacts(agent_id=key, has_live_background=True))
    return tuple(keys)


def _local_descendant_graph(
    root: UUID,
    workers: Mapping[UUID, LiveSubagent],
    identities: Mapping[UUID, WorkerIdentity],
) -> list[NodeActivityFacts[_LocalGraphKey]]:
    children: defaultdict[UUID, list[UUID]] = defaultdict(list)
    for agent, identity in identities.items():
        if agent in workers:
            children[identity.parent].append(agent)
    nodes: list[NodeActivityFacts[_LocalGraphKey]] = [
        NodeActivityFacts(
            agent_id=root,
            visible_to_user=True,
            children=tuple(children.get(root, ())),
        )
    ]
    for agent, worker in workers.items():
        nested = (
            worker.active_descendants_count
            if worker.active_descendants_count is not None
            else worker.active_workers_count
        )
        synth = _synthetic_nested_nodes(nodes, owner=agent, harness_id=None, count=nested)
        working = worker.working if worker.working is not None else worker.status == "running"
        has_sched = (
            worker.has_live_schedule
            if worker.has_live_schedule is not None
            else worker.active_schedules_count > 0
        )
        has_bg = (
            worker.has_live_background
            if worker.has_live_background is not None
            else worker.active_shells_count > 0
        )
        nodes.append(
            NodeActivityFacts(
                agent_id=agent,
                reachable=worker.liveness != "unavailable",
                working=working,
                has_live_schedule=has_sched,
                has_live_background=has_bg,
                visible_to_user=worker.display_to_user,
                children=tuple(children.get(agent, ())),
                harness_descendants=synth,
            )
        )
    return nodes


def _derive_local_row_liveness(
    row: LiveUserAgent,
    workers: Mapping[UUID, LiveSubagent],
    identities: Mapping[UUID, WorkerIdentity],
) -> DerivedLiveness:
    nodes = _local_descendant_graph(row.agent, workers, identities)
    harness_keys: list[_LocalGraphKey] = []
    for child in row.subagents or ():
        if child.source != "harness" or child.external_id is None:
            continue
        h_key: _LocalGraphKey = ("harness", row.agent, child.external_id)
        nested = (
            child.active_descendants_count
            if child.active_descendants_count is not None
            else child.active_workers_count
        )
        synth = _synthetic_nested_nodes(
            nodes, owner=row.agent, harness_id=child.external_id, count=nested
        )
        h_working = child.working if child.working is not None else child.status == "running"
        h_sched = bool(child.has_live_schedule)
        h_bg = bool(child.has_live_background) or (not h_working and not h_sched and not synth)
        nodes.append(
            NodeActivityFacts(
                agent_id=h_key,
                working=h_working,
                has_live_schedule=h_sched,
                has_live_background=h_bg,
                harness_descendants=synth,
            )
        )
        harness_keys.append(h_key)
    root = nodes[0]
    working = row.working if row.working is not None else row.status == "running"
    nodes[0] = NodeActivityFacts(
        agent_id=row.agent,
        reachable=row.liveness != "unavailable",
        working=working,
        has_live_schedule=bool(row.has_live_schedule),
        has_live_background=bool(row.has_live_background),
        visible_to_user=True,
        children=root.children,
        harness_descendants=tuple(harness_keys),
    )
    return derive_liveness_graph(nodes)[row.agent]


def _unique_harness_token(item: BackgroundItem, *, prefix: str, index: int, used: set[str]) -> str:
    candidate = ""
    if item.item_id:
        candidate = _SAFE_TOKEN_RE.sub("-", item.item_id.strip()).strip("-")[:_MAX_TOKEN_LEN]
    if not candidate:
        digest = sha256(
            f"{item.kind.value}:{item.description}:{item.until}:{item.started_at}".encode()
        ).hexdigest()[:12]
        candidate = f"{prefix}-{index}-{digest}"
    token = candidate
    suffix = 2
    while token in used:
        token = f"{candidate[: _MAX_TOKEN_LEN - 8]}-{suffix}"
        suffix += 1
    used.add(token)
    return token


def _epoch_to_utc(epoch: float | None) -> datetime | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC)


def _platform_shell(row: ShellSessionRow) -> LiveShell:
    return LiveShell(
        task_id=f"shell:{row.session_id}",
        kind="shell",
        source="platform",
        harness=None,
        status="running",
        label=row.label,
        started_at=row.created_at,
        inspectable=False,
        uptime_seconds=None,
        shell_session_id=row.session_id,
        expires_at=row.expires_at,
    )


def _harness_shells(
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness
) -> tuple[LiveShell, ...]:
    used: set[str] = set()
    items: list[LiveShell] = []
    for index, item in enumerate(harness_items):
        if item.kind is not BackgroundKind.COMMAND:
            continue
        token = _unique_harness_token(item, prefix="cmd", index=index, used=used)
        items.append(
            LiveShell(
                task_id=f"harness:{token}",
                kind="shell",
                source="harness",
                harness=harness,
                status="running",
                label=item.description,
                started_at=_epoch_to_utc(item.started_at),
                inspectable=False,
                uptime_seconds=None,
                shell_session_id=None,
                expires_at=_epoch_to_utc(item.until),
            )
        )
    return tuple(items)


def _harness_subagents(
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness, node: str
) -> tuple[LiveSubagent, ...]:
    used: set[str] = set()
    workers: list[LiveSubagent] = []
    for index, item in enumerate(harness_items):
        if item.kind is not BackgroundKind.AGENT:
            continue
        token = _unique_harness_token(item, prefix="agent", index=index, used=used)
        started_at = _epoch_to_utc(item.started_at)
        nested = item.active_descendants_count
        workers.append(
            LiveSubagent(
                source="harness",
                agent=None,
                external_id=token,
                alias=None,
                label=item.description,
                status="running" if item.working else "idling",
                harness=harness,
                node=node,
                model=None,
                started_at=started_at,
                last_active_at=started_at,
                display_to_user=False,
                active_shells_count=0,
                active_schedules_count=0,
                active_workers_count=nested,
                working=item.working,
                active=True,
                liveness=derive_state(reachable=True, working=item.working, active=True),
                has_live_schedule=item.has_live_schedule,
                has_live_background=item.has_live_background,
                active_descendants_count=nested,
                active_hidden_descendants_count=nested,
            )
        )
    return tuple(workers)


def has_enabled_schedule(conn: Connection) -> bool:
    try:
        rows = read_schedules(conn)
    except (SQLiteError, ValueError):
        return False
    return any(row.enabled for row in rows)


def _read_agent_schedules(conn: Connection) -> tuple[ActiveSchedule, ...] | None:
    try:
        rows = read_schedules(conn)
    except (SQLiteError, ValueError):
        return None
    if not rows:
        return None
    return tuple(
        ActiveSchedule(
            id=row.id,
            external_id=None,
            source="platform",
            name=row.name,
            status="scheduled",
            trigger_kind=row.trigger.kind,
            cron_expr=row.trigger.cron_expr,
            interval_seconds=row.trigger.interval_seconds,
            run_at=row.trigger.run_at,
            timezone=row.trigger.timezone,
            next_launch_at=row.next_fire_at,
        )
        for row in rows
        if row.enabled
    )


def _combine_schedules(
    platform: tuple[ActiveSchedule, ...] | None, harness_items: tuple[BackgroundItem, ...]
) -> tuple[ActiveSchedule, ...] | None:
    harness_rows: dict[str, ActiveSchedule] = {}
    for index, item in enumerate(harness_items):
        if item.kind in _SCHEDULE_KINDS:
            row = _harness_schedule(index, item)
            harness_rows[row.external_id or ""] = row
    if platform is None and not harness_rows:
        return None
    return tuple(sorted((*(platform or ()), *harness_rows.values()), key=_schedule_order))


def _harness_schedule(index: int, item: BackgroundItem) -> ActiveSchedule:
    identity = f"id:{item.item_id}" if item.item_id else f"observed:{index}:{item.kind.value}"
    fire_epoch = item.scheduled_at if item.scheduled_at is not None else item.until
    scheduled_at = _epoch_to_utc(fire_epoch)
    trigger = "cron" if item.kind is BackgroundKind.CRON else "at"
    raw_name = (item.description or "").strip()[:1024]
    return ActiveSchedule(
        id=None,
        external_id=sha256(identity.encode()).hexdigest(),
        source="harness",
        name=raw_name or "Harness schedule",
        status="scheduled",
        trigger_kind=trigger,
        cron_expr=None,
        interval_seconds=None,
        run_at=scheduled_at if trigger == "at" else None,
        timezone=None,
        next_launch_at=scheduled_at,
    )


def _schedule_order(row: ActiveSchedule) -> tuple[int, bool, float, int, str]:
    next_launch = row.next_launch_at
    return (
        _STATUS_ORDER[row.status],
        next_launch is None,
        next_launch.timestamp() if next_launch is not None else 0,
        -(row.id or 0),
        row.external_id or "",
    )
