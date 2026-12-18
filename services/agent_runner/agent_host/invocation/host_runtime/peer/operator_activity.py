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

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.incarnation.host_sdk import ShellSessionRow
from base.api_contracts.agent_contract import Harness, parse_spawner_agent_id
from base.api_contracts.live_chat import LiveAgentParent, LiveShell, LiveSubagent
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.lm.harness.session import BackgroundItem, BackgroundKind
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    read_client_binding,
)
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    has_schedule_table,
    read_schedules,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_turn,
    read_directory_activity,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnStatus,
)

from ..config import AgentConfig, DirectoryFacts, ManagedBirthFacts
from .agent_label import effective_label
from .chat_view import read_chat_view
from .operator_wire import (
    ActiveSchedule,
    LiveHostModel,
    LiveOperations,
    LiveOperatorAgent,
    WorkerObservation,
)

_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}

_SCHEDULE_KINDS = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112

type LiveScheduleWork = Callable[[UUID], tuple[BackgroundItem, ...]]
type _WorkerStamp = tuple[int, int, int, int]
type _CachedWorker = LiveSubagent | None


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


def inactive_parent_links(
    entries: Sequence[AgentConfig], aliases: LegacyAgentAliases | None
) -> dict[UUID, UUID]:
    parents: dict[UUID, UUID] = {}
    for entry in entries:
        if entry.activate:
            continue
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
class OperatorActivity:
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
    _worker_cache: dict[UUID, tuple[_WorkerStamp, _CachedWorker]] = field(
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
        trust: ClusterTrust | None = None,
    ) -> LiveOperatorAgent | None:
        row = await asyncio.to_thread(
            self._read,
            agent,
            capabilities,
            authorize,
            include_schedules=include_schedules,
            include_shells=include_workers,
            trust=trust,
        )
        if row is None:
            return None
        native = self.schedule_work(agent) if include_schedules or include_workers else ()
        if include_schedules:
            schedules = _combine_schedules(row.active_schedules, native)
            row = row.model_copy(update={"active_schedules": schedules})
        if include_workers:
            harness_shells = _harness_shells(native, harness=row.harness)
            combined_shells = (*(row.shells or ()), *harness_shells)
            harness_workers = _harness_subagents(native, harness=row.harness, node=row.node)
            row = row.model_copy(
                update={
                    "shells": combined_shells or None,
                    "active_shells_count": row.active_shells_count + len(harness_shells),
                    "subagents": harness_workers or None,
                }
            )
            return await self._with_workers(row, membership_verified=trust is not None)
        return row

    async def _with_workers(
        self, row: LiveOperatorAgent, *, membership_verified: bool
    ) -> LiveOperatorAgent:
        identities = self._descendant_identities((row.agent,))
        own_identity = self.workers.get(row.agent)
        if own_identity is not None:
            identities[row.agent] = own_identity
        workers = await self._read_workers(identities, membership_verified=membership_verified)
        own_worker = workers.pop(row.agent, None)
        return row.model_copy(
            update={
                "worker_observations": _observations(workers, identities) or None,
                "worker": own_worker,
                "alias": row.alias if own_worker is None else own_worker.alias,
            }
        )

    async def children(
        self, *roots: UUID, membership_verified: bool = False
    ) -> tuple[WorkerObservation, ...]:
        identities = self._descendant_identities(roots)
        return _observations(
            await self._read_workers(identities, membership_verified=membership_verified),
            identities,
        )

    def _descendant_identities(self, roots: tuple[UUID, ...]) -> dict[UUID, WorkerIdentity]:
        children: defaultdict[UUID, dict[UUID, WorkerIdentity]] = defaultdict(dict)
        for agent, identity in tuple(self.workers.items()):
            if not identity.display_to_user:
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
        *,
        membership_verified: bool,
    ) -> dict[UUID, LiveSubagent]:
        snapshots = await asyncio.to_thread(
            self._snapshot_workers, identities, membership_verified=membership_verified
        )
        return {
            worker.agent: _with_harness_activity(worker, self.schedule_work(worker.agent))
            for worker in snapshots
            if worker.agent is not None
        }

    def _snapshot_workers(
        self,
        identities: Mapping[UUID, WorkerIdentity],
        *,
        membership_verified: bool,
    ) -> tuple[LiveSubagent, ...]:
        agents = [agent for agent in identities if agent in self.agents]
        if not agents or not self._verify_worker_membership(
            membership_verified=membership_verified
        ):
            return ()
        state_dir = self.writes.node.agent_state_dir
        hits, misses = self._partition_cached_workers(agents, state_dir)
        if misses:
            hits.update(self._populate_worker_cache(misses, identities, state_dir))
        return self._collect_worker_results(agents, hits, identities)

    def _verify_worker_membership(self, *, membership_verified: bool) -> bool:
        if membership_verified:
            return True
        try:
            _ = self.writes.read_membership_snapshot()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return False
        return True

    def _partition_cached_workers(
        self, agents: list[UUID], state_dir: Path
    ) -> tuple[dict[UUID, _CachedWorker], dict[UUID, _WorkerStamp]]:
        hits: dict[UUID, _CachedWorker] = {}
        misses: dict[UUID, _WorkerStamp] = {}
        with self._cache_lock:
            for agent in agents:
                stamp = _worker_db_stamp(state_dir, agent)
                if stamp is None:
                    continue
                cached = self._worker_cache.get(agent)
                if cached is not None and cached[0] == stamp:
                    hits[agent] = cached[1]
                else:
                    misses[agent] = stamp
        return hits, misses

    def _populate_worker_cache(
        self,
        misses: Mapping[UUID, _WorkerStamp],
        identities: Mapping[UUID, WorkerIdentity],
        state_dir: Path,
    ) -> dict[UUID, _CachedWorker]:
        loaded = self._load_uncached_workers(tuple(misses), identities)
        with self._cache_lock:
            for agent, entry in loaded.items():
                stamp = _worker_db_stamp(state_dir, agent) or misses[agent]
                self._worker_cache[agent] = (stamp, entry)
        return loaded

    def _collect_worker_results(
        self,
        agents: list[UUID],
        hits: Mapping[UUID, _CachedWorker],
        identities: Mapping[UUID, WorkerIdentity],
    ) -> tuple[LiveSubagent, ...]:
        results: list[LiveSubagent] = []
        for agent in agents:
            worker = hits.get(agent)
            if worker is not None:
                results.append(self._refresh_worker_identity(worker, identities[agent]))
        return tuple(results)

    def _load_uncached_workers(
        self, agents: tuple[UUID, ...], identities: Mapping[UUID, WorkerIdentity]
    ) -> dict[UUID, _CachedWorker]:
        loaded: dict[UUID, _CachedWorker] = {}

        def project(
            agent: UUID, conn: Connection, state: AuthorityState
        ) -> tuple[UUID, _CachedWorker]:
            if not state.writable:
                return agent, None
            return agent, self._worker(agent, identities[agent], conn)

        try:
            for agent, entry in self.writes.read_roster_snapshots(
                agents, project, membership_verified=True
            ):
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

    def _refresh_worker_identity(
        self, worker: LiveSubagent, identity: WorkerIdentity
    ) -> LiveSubagent:
        if worker.agent is None:
            return worker
        shells = self._platform_shell_count(worker.agent)
        alias = None if identity.alias is None else str(identity.alias)
        if (
            worker.active_shells_count == shells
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
            }
        )

    def _worker(self, agent: UUID, identity: WorkerIdentity, conn: Connection) -> LiveSubagent:
        activity = read_directory_activity(conn)
        turn = latest_turn(conn) if has_turn_schema(conn) else None
        running = turn is not None and turn.status is HostTurnStatus.RUNNING
        last_active = identity.last_active_at
        if activity is not None:
            last_active = activity[1] if last_active is None else max(last_active, activity[1])
        node = self.writes.node.local_node
        platform = None if identity.alias is None else _read_agent_schedules(conn)
        return LiveSubagent(
            agent=agent,
            alias=None if identity.alias is None else str(identity.alias),
            label=effective_label(conn, identity.label),
            status="running" if running else "idling",
            harness=self.agents[agent],
            node=node,
            model=identity.model,
            last_active_at=last_active,
            display_to_user=identity.display_to_user,
            active_shells_count=self._platform_shell_count(agent),
            active_schedules_count=len(platform or ()),
        )

    def _read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: HostScopeCheck,
        *,
        include_schedules: bool,
        include_shells: bool = False,
        trust: ClusterTrust | None,
    ) -> LiveOperatorAgent | None:
        harness = self.agents.get(agent)
        if harness is None:
            return None
        current_trust = trust or self.writes.read_membership_snapshot()

        def project(
            _agent: UUID, conn: Connection, state: AuthorityState
        ) -> LiveOperatorAgent | None:
            if not state.writable:
                return None
            authorize(current_trust, state)
            return self._project_activity(
                agent,
                conn,
                harness,
                capabilities,
                include_schedules=include_schedules,
                include_shells=include_shells,
            )

        rows = tuple(self.writes.read_roster_snapshots((agent,), project, membership_verified=True))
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

    def _project_activity(
        self,
        agent: UUID,
        conn: Connection,
        harness: Harness,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool = False,
    ) -> LiveOperatorAgent:
        alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
        node = self.writes.node.local_node
        if read_client_binding(conn) is not None:
            capabilities = capabilities.model_copy(update={"stop": False, "attachments": None})
        turn = latest_turn(conn) if has_turn_schema(conn) else None
        running = turn is not None and turn.status is HostTurnStatus.RUNNING
        platform_shells, shell_count = self._project_shells(agent, include_shells=include_shells)
        chat_view = (
            read_chat_view(
                conn, born_displayed=self.birth_displays is None or self.birth_displays(agent)
            )
            if _reads_chat_view(capabilities)
            else None
        )
        schedules = _read_agent_schedules(conn) if include_schedules and alias is not None else None
        birth = None if self.birth_labels is None else self.birth_labels(agent)
        return LiveOperatorAgent(
            agent=agent,
            harness=harness,
            node=node,
            capabilities=capabilities,
            status="running" if running else "idling",
            chat_view=chat_view,
            alias=None if alias is None else str(alias),
            label=effective_label(conn, birth),
            parent=self._parent(agent),
            host_model=self.models.get(agent),
            active_schedules=schedules,
            shells=platform_shells or None,
            active_shells_count=shell_count,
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
    worker: LiveSubagent, native: tuple[BackgroundItem, ...]
) -> LiveSubagent:
    return worker.model_copy(
        update={
            "active_shells_count": worker.active_shells_count
            + sum(item.kind is BackgroundKind.COMMAND for item in native),
            "active_schedules_count": worker.active_schedules_count
            + len(_combine_schedules(None, native) or ()),
            "active_workers_count": _harness_workers(native),
        }
    )


def _harness_workers(native: tuple[BackgroundItem, ...]) -> int:
    return sum(item.kind is BackgroundKind.AGENT for item in native)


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
    native: tuple[BackgroundItem, ...], *, harness: Harness
) -> tuple[LiveShell, ...]:
    used: set[str] = set()
    items: list[LiveShell] = []
    for index, item in enumerate(native):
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
    native: tuple[BackgroundItem, ...], *, harness: Harness, node: str
) -> tuple[LiveSubagent, ...]:
    used: set[str] = set()
    workers: list[LiveSubagent] = []
    for index, item in enumerate(native):
        if item.kind is not BackgroundKind.AGENT:
            continue
        token = _unique_harness_token(item, prefix="agent", index=index, used=used)
        started_at = _epoch_to_utc(item.started_at)
        workers.append(
            LiveSubagent(
                source="harness",
                agent=None,
                external_id=token,
                alias=None,
                label=item.description,
                status="running",
                harness=harness,
                node=node,
                model=None,
                started_at=started_at,
                last_active_at=started_at,
                display_to_user=False,
                active_shells_count=0,
                active_schedules_count=0,
                active_workers_count=item.active_workers_count,
            )
        )
    return tuple(workers)


def _read_agent_schedules(conn: Connection) -> tuple[ActiveSchedule, ...] | None:
    try:
        if not has_schedule_table(conn):
            return None
        rows = read_schedules(conn)
    except (SQLiteError, ValueError):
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
    platform: tuple[ActiveSchedule, ...] | None, native: tuple[BackgroundItem, ...]
) -> tuple[ActiveSchedule, ...] | None:
    native_rows: dict[str, ActiveSchedule] = {}
    for index, item in enumerate(native):
        if item.kind in _SCHEDULE_KINDS:
            row = _native_schedule(index, item)
            native_rows[row.external_id or ""] = row
    if platform is None and not native_rows:
        return None
    return tuple(sorted((*(platform or ()), *native_rows.values()), key=_schedule_order))


def _native_schedule(index: int, item: BackgroundItem) -> ActiveSchedule:
    identity = f"id:{item.item_id}" if item.item_id else f"observed:{index}:{item.kind.value}"
    scheduled_at = None
    if item.scheduled_at is not None:
        scheduled_at = datetime.fromtimestamp(item.scheduled_at, tz=UTC)
    trigger = "cron" if item.kind is BackgroundKind.CRON else "at"
    return ActiveSchedule(
        id=None,
        external_id=sha256(identity.encode()).hexdigest(),
        source="harness",
        name="Harness schedule",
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
