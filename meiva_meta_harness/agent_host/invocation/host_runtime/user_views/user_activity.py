import asyncio
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import (
    derive_state,
)
from base.api_contracts.conversation.live_chat import (
    ActiveSchedule,
    ChatViewState,
    LiveAgentParent,
    LiveContextUsage,
    LiveDescendant,
    LiveHostModel,
    LiveOperations,
    LiveShell,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva.support.host_sdk import ShellSessionRow
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    effective_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    on_user_roster,
    read_chat_view,
    read_user_choice,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import read_schedules
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, Runner
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}

_SCHEDULE_KINDS = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112

type LiveScheduleWork = Callable[[UUID], Awaitable[tuple[BackgroundItem, ...]]]
type _WorkerStamp = tuple[int, int, int, int]
type _CachedWorker = LiveDescendant | None
type _WorkerCacheEntry = tuple[_WorkerStamp, _CachedWorker, AttachedRunStatus | None]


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
    """A local Agent below another: born there or nested there by the user. Its alias comes
    from `UserActivity.alias_for`."""

    parent: UUID | None
    """Who created it."""
    label: str | None
    born_displayed: bool
    model: str | None
    nested_under: UUID | None = None

    @property
    def above(self) -> tuple[UUID, ...]:
        """Every Agent this one is linked under, whether or not the link takes effect."""
        return tuple(one for one in (self.parent, self.nested_under) if one is not None)


def worker_identity(entry: AgentConfig) -> WorkerIdentity | None:
    if entry.parent is None and entry.nested_under is None:
        return None
    return WorkerIdentity(
        entry.parent, entry.label, entry.display_to_user, entry.model, entry.nested_under
    )


@dataclass(frozen=True, slots=True)
class UserActivity:
    writes: HostLocalWrites
    agents: Mapping[UUID, Harness]
    alias_for: Callable[[UUID], int | None]
    schedule_work: LiveScheduleWork
    models: Mapping[UUID, LiveHostModel]
    workers: Mapping[UUID, WorkerIdentity]
    shell_counts: Callable[[Iterable[UUID]], Mapping[UUID, int]] | None = None
    shell_rows: Callable[[UUID], tuple[ShellSessionRow, ...]] | None = None
    birth_labels: Callable[[UUID], str | None] | None = None
    birth_displays: Callable[[UUID], bool] | None = None
    context_usage: Callable[[UUID], ContextUsage | None] | None = None
    read_attached_in_conn: Callable[[UUID, Connection, Runner], AttachedRunStatus | None] | None = (
        None
    )
    has_bridge_binding: Callable[[UUID], bool] | None = None
    running_turn_id: Callable[[UUID], str | None] = field(kw_only=True)
    has_workspace: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    last_contact: Callable[[UUID], datetime | None] | None = field(default=None, kw_only=True)
    _worker_cache: dict[UUID, _WorkerCacheEntry] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _cache_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    async def read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveUserAgent | None:
        row = await asyncio.to_thread(
            self._read,
            agent,
            capabilities,
            include_schedules=include_schedules,
            include_shells=include_workers,
        )
        if row is None:
            return None
        harness_items = (
            await self.schedule_work(agent) if include_schedules or include_workers else ()
        )
        if include_schedules:
            schedules = _combine_schedules(row.active_schedules, harness_items)
            row = row.model_copy(update={"active_schedules": schedules})
        if include_workers:
            harness_shells = _harness_shells(harness_items, harness=row.harness)
            combined_shells = (*(row.shells or ()), *harness_shells)
            own_descendants = _harness_descendants(
                harness_items, harness=row.harness, node=row.node
            )
            row = row.model_copy(
                update={
                    "shells": combined_shells or None,
                    "active_shells_count": row.active_shells_count + len(harness_shells),
                    "has_live_background": _has_turn(harness_items),
                    "descendants": own_descendants or None,
                }
            )
            return await self._with_workers(row)
        return row

    async def _with_workers(self, row: LiveUserAgent) -> LiveUserAgent:
        identities = self._descendant_identities((row.agent,))
        own_identity = self.workers.get(row.agent)
        if own_identity is not None:
            identities[row.agent] = own_identity
        workers, harness = await self._read_workers(identities)
        own_worker = workers.pop(row.agent, None)
        # The row carries its own harness's descendants itself.
        _ = harness.pop(row.agent, None)
        return row.model_copy(
            update={
                "worker_observations": _observations(workers, harness, identities) or None,
                "worker": own_worker,
            }
        )

    async def children(
        self, *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]:
        identities = self._descendant_identities(roots, include_visible=include_visible)
        workers, harness = await self._read_workers(identities)
        return _observations(workers, harness, identities)

    def _descendant_identities(
        self, roots: tuple[UUID, ...], *, include_visible: bool = False
    ) -> dict[UUID, WorkerIdentity]:
        children: defaultdict[UUID, dict[UUID, WorkerIdentity]] = defaultdict(dict)
        for agent, identity in tuple(self.workers.items()):
            if include_visible or not identity.born_displayed:
                for above in identity.above:
                    children[above][agent] = identity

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
    ) -> tuple[dict[UUID, LiveDescendant], dict[UUID, tuple[LiveDescendant, ...]]]:
        """The worker Agents, and what each one's own harness runs below it."""
        snapshots = await asyncio.to_thread(self._snapshot_workers, identities)
        workers: dict[UUID, LiveDescendant] = {}
        harness: dict[UUID, tuple[LiveDescendant, ...]] = {}
        for worker in snapshots:
            if worker.agent is None:
                continue
            items = await self.schedule_work(worker.agent)
            listed = worker
            if worker.active_shells_count and self.shell_rows is not None:
                shells = tuple(_platform_shell(row) for row in self.shell_rows(worker.agent))
                listed = worker.model_copy(update={"shells": shells})
            provenance = self.agents[worker.agent]
            workers[worker.agent] = _with_harness_activity(listed, items, harness=provenance)
            harness[worker.agent] = _harness_descendants(
                items, harness=provenance, node=worker.node
            )
        return workers, harness

    def _snapshot_workers(
        self,
        identities: Mapping[UUID, WorkerIdentity],
    ) -> tuple[LiveDescendant, ...]:
        agents = [agent for agent in identities if agent in self.agents]
        if not agents:
            return ()
        state_dir = self.writes.node.agent_state_dir
        hits, misses = self._partition_cached_workers(agents, state_dir)
        # One read for all of them: a Host can have thousands of hidden workers.
        shells = self._running_shells(agents)
        if misses:
            hits.update(self._populate_worker_cache(misses, identities, state_dir, shells))
        return self._collect_worker_results(agents, hits, identities, shells)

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
        shells: Mapping[UUID, int],
    ) -> dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
        loaded = self._load_uncached_workers(tuple(misses), identities, shells)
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
        shells: Mapping[UUID, int],
    ) -> tuple[LiveDescendant, ...]:
        results: list[LiveDescendant] = []
        for agent in agents:
            worker, attached = hits.get(agent, (None, None))
            if worker is not None:
                results.append(
                    self._refresh_worker_identity(
                        worker, identities[agent], attached, shells=shells.get(agent, 0)
                    )
                )
        return tuple(results)

    def _load_uncached_workers(
        self,
        agents: tuple[UUID, ...],
        identities: Mapping[UUID, WorkerIdentity],
        shells: Mapping[UUID, int],
    ) -> dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
        loaded: dict[UUID, tuple[_CachedWorker, AttachedRunStatus | None]] = {}

        def project(
            agent: UUID, conn: Connection, hosted: Hosted
        ) -> tuple[UUID, tuple[_CachedWorker, AttachedRunStatus | None]]:
            if not hosted.active:
                return agent, (None, None)
            worker = self._worker(
                agent, identities[agent], conn, hosted.runner, shells=shells.get(agent, 0)
            )
            return agent, worker

        try:
            for agent, entry in self.writes.read_roster_snapshots(agents, project):
                loaded[agent] = entry
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return loaded
        return loaded

    def _running_shells(self, agents: Iterable[UUID]) -> Mapping[UUID, int]:
        return {} if self.shell_counts is None else self.shell_counts(agents)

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
        worker: LiveDescendant,
        identity: WorkerIdentity,
        attached: AttachedRunStatus | None,
        *,
        shells: int,
    ) -> LiveDescendant:
        if worker.agent is None:
            return worker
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
        ):
            return worker
        return worker.model_copy(
            update={
                "model": identity.model,
                "active_shells_count": shells,
                "status": status,
                "working": working,
                "active": is_active,
                "liveness": liveness,
            }
        )

    def _worker(
        self,
        agent: UUID,
        identity: WorkerIdentity,
        conn: Connection,
        runner: Runner,
        *,
        shells: int,
    ) -> tuple[LiveDescendant, AttachedRunStatus | None]:
        alias = self.alias_for(agent)
        node = self.writes.node.local_node
        platform = None if alias is None else _read_agent_schedules(conn)
        attached = (
            None
            if self.read_attached_in_conn is None
            else self.read_attached_in_conn(agent, conn, runner)
        )
        reachable, working = self._foreground_state(agent, attached)
        schedules = len(platform or ())
        is_active = working or shells > 0 or schedules > 0
        return (
            LiveDescendant(
                agent=agent,
                alias=None if alias is None else str(alias),
                label=effective_label(conn, identity.label),
                status="running" if working else "idling",
                harness=self.agents[agent],
                node=node,
                model=identity.model,
                last_active_at=read_last_activity(conn),
                display_to_user=on_user_roster(
                    born_displayed=identity.born_displayed, choice=read_user_choice(conn)
                ),
                active_schedules=platform or None,
                active_shells_count=shells,
                active_schedules_count=schedules,
                working=working,
                active=is_active,
                liveness=derive_state(reachable=reachable, working=working, active=is_active),
            ),
            attached,
        )

    def _read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool = False,
    ) -> LiveUserAgent | None:
        harness = self.agents.get(agent)
        if harness is None:
            return None

        def project(_agent: UUID, conn: Connection, hosted: Hosted) -> LiveUserAgent | None:
            if not hosted.active:
                return None
            return self._project_activity(
                agent,
                conn,
                hosted,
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
        return (), self._running_shells((agent,)).get(agent, 0)

    def _parent(self, agent: UUID) -> LiveAgentParent | None:
        identity = self.workers.get(agent)
        if identity is None or identity.parent is None:
            return None
        alias = self.alias_for(identity.parent)
        return LiveAgentParent(agent=identity.parent, alias=None if alias is None else str(alias))

    def _nested_under(self, agent: UUID) -> UUID | None:
        identity = self.workers.get(agent)
        return None if identity is None else identity.nested_under

    def _chat_view_for(self, agent: UUID, conn: Connection) -> ChatViewState:
        born_displayed = self.birth_displays is None or self.birth_displays(agent)
        return read_chat_view(conn, born_displayed=born_displayed)

    def _project_activity(
        self,
        agent: UUID,
        conn: Connection,
        hosted: Hosted,
        harness: Harness,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool = False,
    ) -> LiveUserAgent:
        alias = self.alias_for(agent)
        node = self.writes.node.local_node
        runner = hosted.runner
        capabilities = self._effective_capabilities(agent, runner, capabilities)
        attached = (
            None
            if self.read_attached_in_conn is None
            else self.read_attached_in_conn(agent, conn, runner)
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
            last_seen_at=(
                None if reachable or self.last_contact is None else self.last_contact(agent)
            ),
            chat_view=self._chat_view_for(agent, conn),
            alias=None if alias is None else str(alias),
            label=effective_label(conn, birth),
            parent=self._parent(agent),
            host_model=self.models.get(agent),
            context_usage=self._context_reading(agent),
            active_schedules=schedules,
            shells=platform_shells or None,
            active_shells_count=shell_count,
            moving_to=hosted.moving_to,
            nested_under=self._nested_under(agent),
        )

    def _effective_capabilities(
        self, agent: UUID, runner: Runner, capabilities: LiveOperations
    ) -> LiveOperations:
        if runner is Runner.CLOUD:
            return capabilities.model_copy(
                update={"stop": False, "attachments": None, "workspace_files": None}
            )
        if runner is Runner.HOST:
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


def _observations(
    workers: Mapping[UUID, LiveDescendant],
    harness: Mapping[UUID, tuple[LiveDescendant, ...]],
    identities: Mapping[UUID, WorkerIdentity],
) -> tuple[WorkerObservation, ...]:
    # A worker hangs below its birth parent; a nesting replaces it where the Hosts' answers are
    # merged, and a root that was nested has only the other link to name here. A harness's
    # descendant hangs below the Agent that runs it.
    return (
        *(
            WorkerObservation(parent=identities[agent].above[0], worker=worker)
            for agent, worker in workers.items()
        ),
        *(
            WorkerObservation(parent=agent, worker=below)
            for agent, listed in harness.items()
            for below in listed
        ),
    )


def _with_harness_activity(
    worker: LiveDescendant, harness_items: tuple[BackgroundItem, ...], *, harness: Harness
) -> LiveDescendant:
    shells = (*(worker.shells or ()), *_harness_shells(harness_items, harness=harness))
    schedules = _combine_schedules(worker.active_schedules, harness_items)
    active_shells = worker.active_shells_count + sum(
        item.kind is BackgroundKind.COMMAND and item.parent_id is None for item in harness_items
    )
    turn = _has_turn(harness_items)
    working = worker.working if worker.working is not None else worker.status == "running"
    reachable = worker.liveness != "unavailable"
    is_active = working or bool(schedules) or active_shells > 0 or turn
    return worker.model_copy(
        update={
            "status": "running" if working else "idling",
            "working": working,
            "active": is_active,
            "liveness": derive_state(reachable=reachable, working=working, active=is_active),
            "has_live_background": turn,
            "shells": shells or None,
            "active_schedules": schedules,
            "active_shells_count": active_shells,
            "active_schedules_count": len(schedules or ()),
        }
    )


def _has_turn(items: tuple[BackgroundItem, ...]) -> bool:
    return any(item.kind is BackgroundKind.TURN and item.parent_id is None for item in items)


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
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness, owner: str | None = None
) -> tuple[LiveShell, ...]:
    """The commands that `owner`, a sub-agent's item id (None: the session), started."""
    used: set[str] = set()
    items: list[LiveShell] = []
    for index, item in enumerate(harness_items):
        if item.kind is not BackgroundKind.COMMAND or item.parent_id != owner:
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


def _harness_descendants(
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness, node: str
) -> tuple[LiveDescendant, ...]:
    used: set[str] = set()
    agents = [
        (item, _unique_harness_token(item, prefix="agent", index=index, used=used))
        for index, item in enumerate(harness_items)
        if item.kind is BackgroundKind.AGENT
    ]
    tokens = {item.item_id: token for item, token in agents if item.item_id is not None}
    return tuple(
        _harness_descendant(
            item,
            token,
            parent_token=None if item.parent_id is None else tokens.get(item.parent_id),
            own=()
            if item.item_id is None
            else tuple(one for one in harness_items if one.parent_id == item.item_id),
            harness=harness,
            node=node,
        )
        for item, token in agents
    )


def _harness_descendant(
    item: BackgroundItem,
    token: str,
    *,
    parent_token: str | None,
    own: tuple[BackgroundItem, ...],
    harness: Harness,
    node: str,
) -> LiveDescendant:
    """The row of one harness sub-agent; `own` is what it started itself."""
    shells = _harness_shells(own, harness=harness, owner=item.item_id)
    schedules = _combine_schedules(None, tuple(replace(one, parent_id=None) for one in own))
    started_at = _epoch_to_utc(item.started_at)
    return LiveDescendant(
        source="harness",
        agent=None,
        external_id=token,
        alias=None,
        parent_id=parent_token,
        label=item.description,
        status="running" if item.working else "idling",
        harness=harness,
        node=node,
        model=None,
        started_at=started_at,
        last_active_at=started_at,
        display_to_user=False,
        shells=shells or None,
        active_schedules=schedules,
        active_shells_count=len(shells),
        active_schedules_count=len(schedules or ()),
        working=item.working,
        has_live_background=any(one.kind is BackgroundKind.TURN for one in own),
    )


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
        if item.kind in _SCHEDULE_KINDS and item.parent_id is None:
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
