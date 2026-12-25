import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import (
    derive_state,
)
from base.api_contracts.conversation.live_chat import (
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
from base.lm.harness.session import BackgroundItem
from meiva.support.host_sdk import ShellSessionRow
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    RosterCache,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
    read_record,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    on_user_roster,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.harness_projection import (
    combine_schedules,
    harness_descendants,
    harness_shells,
    has_turn,
    platform_shell,
    with_harness_activity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.roster_filter import (
    active_worker_entries,
    add_hidden_ancestors,
    children_index_from,
    missing_external_records,
    prune_idle_workers,
    select_cold_candidates,
    worker_observations,
    workers_below,
    workers_from,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.roster_filter import (
    not_focused as not_focused,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, RosterFlags, Runner

type LiveScheduleWork = Callable[
    [Sequence[UUID]], Awaitable[Mapping[UUID, tuple[BackgroundItem, ...]]]
]
type _WorkerKey = tuple[AgentRecord, WorkerIdentity, Runner, int | None, int, bool, bool]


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
    above: tuple[UUID, ...] = field(init=False, repr=False, compare=False)
    """Every Agent this one is linked under, whether or not the link takes effect."""

    def __post_init__(self) -> None:
        if self.parent is not None and self.nested_under is not None:
            above: tuple[UUID, ...] = (self.parent, self.nested_under)
        elif self.parent is not None:
            above = (self.parent,)
        elif self.nested_under is not None:
            above = (self.nested_under,)
        else:
            above = ()
        object.__setattr__(self, "above", above)


def worker_identity(entry: AgentConfig, model: str | None) -> WorkerIdentity | None:
    if entry.parent is None and entry.nested_under is None:
        return None
    return WorkerIdentity(
        entry.parent, entry.label, entry.display_to_user, model, entry.nested_under
    )


@dataclass(frozen=True, slots=True)
class _Read:
    """What one pass reads before it builds rows."""

    hosted: Mapping[UUID, Hosted]
    records: Mapping[UUID, AgentRecord]
    shells: Mapping[UUID, int]
    children: Mapping[UUID, Mapping[UUID, WorkerIdentity]]


@dataclass(frozen=True, slots=True)
class RosterPassData:
    """What one single-pass roster read returns to `HostLocalAPI.read_roster`."""

    agents: tuple[LiveUserAgent, ...]
    workers: tuple[WorkerObservation, ...]
    birth: dict[UUID, UUID]
    nested: dict[UUID, UUID]
    hosted: Mapping[UUID, Hosted]
    records: Mapping[UUID, AgentRecord]


@dataclass(frozen=True, slots=True)
class _PreparedRoster:
    hosted: Mapping[UUID, Hosted]
    birth: dict[UUID, UUID]
    nested: dict[UUID, UUID]
    records: dict[UUID, AgentRecord]
    read: _Read
    rows: tuple[LiveUserAgent, ...]
    workers_by_listed: dict[UUID, dict[UUID, WorkerIdentity]]
    remote_identities: dict[UUID, WorkerIdentity]
    missing_external: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class _WarmRosterPass:
    seq: int
    local_agents: tuple[UUID, ...]
    schedule_agents: tuple[UUID, ...]
    capabilities: LiveOperations
    running: dict[UUID, str]
    shells: dict[UUID, int]
    items: dict[UUID, tuple[BackgroundItem, ...]]
    visible_dynamic: tuple[tuple[UUID, ContextUsage | None, LiveHostModel | None, bool | None], ...]
    worker_dynamic: tuple[tuple[UUID, str | None, bool | None], ...]
    result: RosterPassData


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
    birth_fork_sources: Callable[[UUID], UUID | None] | None = None
    context_usage: Callable[[UUID], ContextUsage | None] | None = None
    read_attached_in_conn: Callable[[UUID, Connection, Runner], AttachedRunStatus | None] | None = (
        None
    )
    has_bridge_binding: Callable[[UUID], bool] | None = None
    running_turn_id: Callable[[UUID], str | None] = field(kw_only=True)
    has_workspace: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    last_contact: Callable[[UUID], datetime | None] | None = field(default=None, kw_only=True)
    records: RosterCache[AgentRecord] = field(
        default_factory=RosterCache[AgentRecord], init=False, repr=False, compare=False
    )
    _workers_built: dict[UUID, tuple[_WorkerKey, LiveDescendant]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _db_paths: dict[UUID, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _warm_pass: list[_WarmRosterPass | None] = field(
        default_factory=lambda: [None], init=False, repr=False, compare=False
    )

    async def read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveUserAgent | None:
        rows = await self.read_many(
            (agent,),
            capabilities,
            include_schedules=include_schedules,
            include_workers=include_workers,
        )
        return rows[0] if rows else None

    # meiva:note
    # One pass for a whole list: one registry query, one query for all shell counts, one index of
    # who is below whom, and an agent.db is opened only when it changed. The Agent list is
    # rebuilt on every change, so a cost paid once per row is paid hundreds of times a second.
    async def read_many(
        self,
        agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> tuple[LiveUserAgent, ...]:
        """The rows of those of `agents` this Host runs as active."""
        read, rows, workers = await asyncio.to_thread(
            self._read_rows,
            agents,
            capabilities,
            include_schedules=include_schedules,
            include_workers=include_workers,
        )
        wanted = (
            {row.agent for row in rows} if include_schedules or include_workers else set[UUID]()
        )
        wanted.update(one for found in workers.values() for one in found)
        items: Mapping[UUID, tuple[BackgroundItem, ...]] = (
            await self.schedule_work(tuple(wanted)) if wanted else {}
        )
        return tuple(
            self._complete(
                row,
                items,
                read,
                workers.get(row.agent),
                include_schedules=include_schedules,
                include_workers=include_workers,
            )
            for row in rows
        )

    def _complete(
        self,
        row: LiveUserAgent,
        items: Mapping[UUID, tuple[BackgroundItem, ...]],
        read: _Read,
        workers: Mapping[UUID, WorkerIdentity] | None,
        *,
        include_schedules: bool,
        include_workers: bool,
        prune_idle: bool = False,
        keep_hidden: frozenset[UUID] = frozenset(),
    ) -> LiveUserAgent:
        """Add what the Agent's harness and the Agents below it run."""
        harness_items = items.get(row.agent, ())
        if include_schedules:
            schedules = combine_schedules(row.active_schedules, harness_items)
            row = row.model_copy(update={"active_schedules": schedules})
        if not include_workers:
            return row
        built_shells = harness_shells(harness_items, harness=row.harness)
        combined_shells = (*(row.shells or ()), *built_shells)
        own_descendants = harness_descendants(harness_items, harness=row.harness, node=row.node)
        identities = dict(workers or {})
        own_identity = self.workers.get(row.agent)
        if own_identity is not None:
            identities[row.agent] = own_identity
        below, harness = self._with_harness(identities, read, items)
        own_worker = below.pop(row.agent, None)
        # The row carries its own harness's descendants itself.
        _ = harness.pop(row.agent, None)
        if prune_idle:
            below, harness = prune_idle_workers(
                below,
                harness,
                {agent: item.above for agent, item in identities.items()},
                keep_hidden=keep_hidden,
            )
        return row.model_copy(
            update={
                "shells": combined_shells or None,
                "active_shells_count": row.active_shells_count + len(built_shells),
                "has_live_background": has_turn(harness_items),
                "descendants": own_descendants or None,
                "worker_observations": worker_observations(below, harness, identities) or None,
                "worker": own_worker,
            }
        )

    async def records_of(self, agents: Sequence[UUID]) -> dict[UUID, AgentRecord]:
        """What each database says; an Agent this Host does not have, or without one, is absent."""

        def read() -> dict[UUID, AgentRecord]:
            return self._records(agents, self.writes.read_hosted(agents))

        return await asyncio.to_thread(read)

    async def children(
        self, *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]:
        def read() -> tuple[dict[UUID, WorkerIdentity], _Read]:
            index = self._children_index(include_visible=include_visible)
            identities = workers_below(roots, index)
            hosted = self.writes.read_hosted(tuple(identities))
            return identities, _Read(
                hosted,
                self._records(tuple(identities), hosted),
                self._running_shells(identities),
                index,
            )

        identities, found = await asyncio.to_thread(read)
        items: Mapping[UUID, tuple[BackgroundItem, ...]] = (
            await self.schedule_work(tuple(identities)) if identities else {}
        )
        workers, harness = self._with_harness(identities, found, items)
        return worker_observations(workers, harness, identities)

    def _children_index(
        self, *, include_visible: bool = False
    ) -> Mapping[UUID, Mapping[UUID, WorkerIdentity]]:
        return children_index_from(tuple(self.workers.items()), include_visible=include_visible)

    def _records(
        self, agents: Sequence[UUID], hosted: Mapping[UUID, Hosted]
    ) -> dict[UUID, AgentRecord]:
        def project(agent: UUID, conn: Connection, row: Hosted) -> AgentRecord:
            attached = (
                None
                if self.read_attached_in_conn is None
                else self.read_attached_in_conn(agent, conn, row.runner)
            )
            return read_record(conn, attached)

        return dict(self.writes.read_keyed(agents, project, self.records, hosted))

    def _db_path_list(self, agents_seq: Sequence[UUID]) -> list[str]:
        if len(self._db_paths) > max(len(agents_seq) * 2, 1024):
            self._db_paths.clear()
        state = self.writes.node.agent_state_dir
        paths = self._db_paths
        result: list[str] = []
        for agent in agents_seq:
            path = paths.get(agent)
            if path is None:
                path = f"{state}/{agent}/agent.db"
                paths[agent] = path
            result.append(path)
        return result

    def _select_cold_candidates(
        self,
        agents_seq: Sequence[UUID],
        workers_map: Mapping[UUID, WorkerIdentity],
        hosted: Mapping[UUID, Hosted],
        roster_flags: Mapping[UUID, RosterFlags],
        shells: Mapping[UUID, int],
        is_focused: Callable[[UUID], bool],
        keep_hidden: frozenset[UUID],
    ) -> tuple[list[UUID], list[UUID]]:
        return select_cold_candidates(
            agents_seq,
            workers=workers_map,
            local_harnesses=self.agents,
            hosted=hosted,
            roster_flags=roster_flags,
            shells=shells,
            running_turn_id=self.running_turn_id,
            is_focused=is_focused,
            versions=self.writes.changes.versions(self._db_path_list(agents_seq)),
            heard_from=self.writes.changes.heard_from(),
            keep_hidden=keep_hidden,
        )

    async def _hydrate_schedule_work(
        self,
        candidates: Sequence[UUID],
        skipped_host: Sequence[UUID],
        workers_map: Mapping[UUID, WorkerIdentity],
        hosted: Mapping[UUID, Hosted],
        records: dict[UUID, AgentRecord],
    ) -> dict[UUID, tuple[BackgroundItem, ...]]:
        items = dict(await self.schedule_work((*candidates, *skipped_host)))
        if not items:
            return items
        late_needed = {agent for agent in skipped_host if items.get(agent)}
        if not late_needed:
            return items
        seeded = set(late_needed)
        add_hidden_ancestors(late_needed, workers_map, hosted)
        late_list = [agent for agent in late_needed if agent not in records]
        if late_list:
            records.update(await asyncio.to_thread(self._records, late_list, hosted))
        if len(late_needed) > len(seeded):
            queried = set(candidates)
            queried.update(skipped_host)
            extra = [agent for agent in late_needed if agent not in queried]
            if extra:
                items.update(await self.schedule_work(extra))
        return items

    def _build_prepared_roster(
        self,
        local_agents: Sequence[UUID],
        capabilities: LiveOperations,
        hosted: Mapping[UUID, Hosted],
        birth: dict[UUID, UUID],
        nested: dict[UUID, UUID],
        workers_map: Mapping[UUID, WorkerIdentity],
        records: dict[UUID, AgentRecord],
        shells: Mapping[UUID, int],
        *,
        select_listed: Callable[
            [Mapping[UUID, AgentRecord], Mapping[UUID, WorkerIdentity]], tuple[UUID, ...]
        ],
        select_roots: Callable[
            [Mapping[UUID, UUID], Mapping[UUID, UUID], Sequence[UUID], Mapping[UUID, Hosted]],
            tuple[UUID, ...],
        ],
    ) -> _PreparedRoster:
        listed = select_listed(records, workers_map)
        run = tuple(agent for agent in listed if agent in self.agents)
        local_set = set(local_agents)
        index = children_index_from(
            active_worker_entries(workers_map, records, local_set), include_visible=False
        )
        workers_by_listed, below_listed = workers_from(run, workers_map, index, self.agents)
        active_listed = tuple(
            agent
            for agent in run
            if (found := hosted.get(agent)) is not None and found.active and agent in records
        )
        roots = select_roots(birth, nested, active_listed, hosted)
        remote_identities = workers_below(roots, index) if roots else {}
        missing = missing_external_records(below_listed, remote_identities, records, local_set)
        if missing:
            records.update(self._records(missing, hosted))
        read = _Read(hosted, records, shells, index)
        rows = tuple(
            self._project_activity(
                agent,
                read,
                self.agents[agent],
                capabilities,
                include_schedules=True,
                include_shells=True,
                workers=workers_map,
            )
            for agent in active_listed
        )
        return _PreparedRoster(
            hosted,
            birth,
            nested,
            records,
            read,
            rows,
            workers_by_listed,
            remote_identities,
            missing,
        )

    def _live_running(self, agents: Sequence[UUID]) -> dict[UUID, str]:
        running: dict[UUID, str] = {}
        lookup = self.running_turn_id
        for agent in agents:
            turn = lookup(agent)
            if turn is not None:
                running[agent] = turn
        return running

    def _visible_dynamic(
        self,
        rows: Sequence[LiveUserAgent],
        records: Mapping[UUID, AgentRecord],
    ) -> tuple[tuple[UUID, ContextUsage | None, LiveHostModel | None, bool | None], ...]:
        ctx = self.context_usage
        bridge = self.has_bridge_binding
        models = self.models
        return tuple(
            (
                row.agent,
                None if ctx is None else ctx(row.agent),
                models.get(row.agent),
                (
                    None
                    if bridge is None or records[row.agent].attached is None
                    else bridge(row.agent)
                ),
            )
            for row in rows
        )

    def _active_worker_dynamic(
        self, prepared: _PreparedRoster
    ) -> tuple[tuple[UUID, str | None, bool | None], ...]:
        ids: set[UUID] = set()
        for found in prepared.workers_by_listed.values():
            ids.update(agent for agent in found if agent in prepared.records)
        ids.update(agent for agent in prepared.remote_identities if agent in prepared.records)
        if not ids:
            return ()
        workers = self.workers
        bridge = self.has_bridge_binding
        records = prepared.records
        return tuple(
            (
                agent,
                None if (ident := workers.get(agent)) is None else ident.model,
                None if bridge is None or records[agent].attached is None else bridge(agent),
            )
            for agent in sorted(ids)
        )

    def _warm_hit_matches(
        self,
        warm: _WarmRosterPass,
        local_tuple: tuple[UUID, ...],
        capabilities: LiveOperations,
        items: Mapping[UUID, tuple[BackgroundItem, ...]],
    ) -> bool:
        if (
            self.writes.changes.seq != warm.seq
            or capabilities != warm.capabilities
            or local_tuple != warm.local_agents
            or dict(items) != warm.items
            or self._live_running(local_tuple) != warm.running
            or dict(self._running_shells(local_tuple)) != warm.shells
        ):
            return False
        if self._visible_dynamic(warm.result.agents, warm.result.records) != warm.visible_dynamic:
            return False
        if warm.worker_dynamic:
            workers = self.workers
            bridge = self.has_bridge_binding
            records = warm.result.records
            current_workers = tuple(
                (
                    agent,
                    None if (ident := workers.get(agent)) is None else ident.model,
                    None if bridge is None or records[agent].attached is None else bridge(agent),
                )
                for agent, _, _ in warm.worker_dynamic
            )
            if current_workers != warm.worker_dynamic:
                return False
        return True

    async def _try_warm_roster(
        self,
        local_tuple: tuple[UUID, ...],
        capabilities: LiveOperations,
    ) -> RosterPassData | None:
        warm = self._warm_pass[0]
        if warm is None or self.writes.changes.seq != warm.seq:
            return None
        if capabilities != warm.capabilities or local_tuple != warm.local_agents:
            return None
        items = await self.schedule_work(warm.schedule_agents)
        if not self._warm_hit_matches(warm, local_tuple, capabilities, items):
            return None
        return warm.result

    def _finish_roster_pass(
        self,
        prepared: _PreparedRoster,
        items: dict[UUID, tuple[BackgroundItem, ...]],
        *,
        keep_hidden: frozenset[UUID],
        can_cache: bool,
        seq_before: int,
        local_tuple: tuple[UUID, ...],
        schedule_agents: tuple[UUID, ...],
        capabilities: LiveOperations,
        shells: Mapping[UUID, int],
    ) -> RosterPassData:
        agents = tuple(
            self._complete(
                row,
                items,
                prepared.read,
                prepared.workers_by_listed.get(row.agent),
                include_schedules=True,
                include_workers=True,
                prune_idle=True,
                keep_hidden=keep_hidden,
            )
            for row in prepared.rows
        )
        remote_workers, remote_harness = self._with_harness(
            prepared.remote_identities, prepared.read, items
        )
        remote_workers, remote_harness = prune_idle_workers(
            remote_workers,
            remote_harness,
            {agent: item.above for agent, item in prepared.remote_identities.items()},
            keep_hidden=keep_hidden,
        )
        workers = (
            worker_observations(remote_workers, remote_harness, prepared.remote_identities)
            if remote_workers or remote_harness
            else ()
        )
        result = RosterPassData(
            agents, workers, prepared.birth, prepared.nested, prepared.hosted, prepared.records
        )
        if (
            can_cache
            and not prepared.missing_external
            and all(row.liveness != "unavailable" for row in agents)
        ):
            self._warm_pass[0] = _WarmRosterPass(
                seq=seq_before,
                local_agents=local_tuple,
                schedule_agents=schedule_agents,
                capabilities=capabilities,
                running=self._live_running(local_tuple),
                shells=dict(shells),
                items=items,
                visible_dynamic=self._visible_dynamic(agents, prepared.records),
                worker_dynamic=self._active_worker_dynamic(prepared),
                result=result,
            )
        return result

    async def read_roster_pass(
        self,
        local_agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        select_listed: Callable[
            [Mapping[UUID, AgentRecord], Mapping[UUID, WorkerIdentity]], tuple[UUID, ...]
        ],
        select_roots: Callable[
            [Mapping[UUID, UUID], Mapping[UUID, UUID], Sequence[UUID], Mapping[UUID, Hosted]],
            tuple[UUID, ...],
        ],
        is_focused: Callable[[UUID], bool] = not_focused,
        keep_hidden: frozenset[UUID] = frozenset(),
    ) -> RosterPassData:
        """Read a Host's roster rows, remote-root hidden workers, and registry state in one pass:
        one `host.db` read, one `shells.sqlite3` read, and `agent.db` opens only for visible,
        focused, shown, scheduled, active, non-HOST, or recently mutated Agents."""
        can_cache = (
            not keep_hidden
            and is_focused is not_focused
            and self.writes.changes.heard_from() is not None
        )
        local_tuple = tuple(local_agents) if can_cache else ()
        if (
            can_cache
            and (hit := await self._try_warm_roster(local_tuple, capabilities)) is not None
        ):
            return hit
        seq_before = self.writes.changes.seq if can_cache else 0

        def prepare() -> tuple[
            Mapping[UUID, Hosted],
            dict[UUID, UUID],
            dict[UUID, UUID],
            dict[UUID, WorkerIdentity],
            dict[UUID, AgentRecord],
            Mapping[UUID, int],
            list[UUID],
            list[UUID],
        ]:
            workers_map = dict(self.workers.items())
            hosted, birth, nested, roster_flags = self.writes.read_registry_with_flags()
            for agent, identity in workers_map.items():
                if identity.parent is not None:
                    birth[agent] = identity.parent
            shells = self._running_shells(local_agents)
            candidates, skipped_host = self._select_cold_candidates(
                local_agents, workers_map, hosted, roster_flags, shells, is_focused, keep_hidden
            )
            recs = self._records(candidates, hosted)
            return hosted, birth, nested, workers_map, recs, shells, candidates, skipped_host

        (
            hosted,
            birth,
            nested,
            workers_map,
            records,
            shells,
            candidates,
            skipped_host,
        ) = await asyncio.to_thread(prepare)
        items = await self._hydrate_schedule_work(
            candidates, skipped_host, workers_map, hosted, records
        )
        # Keep `_build_prepared_roster` off the event loop: it can check bridge bindings in host.db
        # and fetch worker records absent from `local_agents`.
        prepared = await asyncio.to_thread(
            self._build_prepared_roster,
            local_agents,
            capabilities,
            hosted,
            birth,
            nested,
            workers_map,
            records,
            shells,
            select_listed=select_listed,
            select_roots=select_roots,
        )
        if prepared.missing_external:
            items.update(await self.schedule_work(prepared.missing_external))
        return self._finish_roster_pass(
            prepared,
            items,
            keep_hidden=keep_hidden,
            can_cache=can_cache,
            seq_before=seq_before,
            local_tuple=local_tuple,
            schedule_agents=(*candidates, *skipped_host),
            capabilities=capabilities,
            shells=shells,
        )

    def _workers_of(
        self, run: Sequence[UUID]
    ) -> tuple[
        Mapping[UUID, Mapping[UUID, WorkerIdentity]],
        dict[UUID, dict[UUID, WorkerIdentity]],
        dict[UUID, WorkerIdentity],
    ]:
        """The workers index, the workers below each of `run`, and every worker whose own entry is
        read: those below, and each of `run` that is a worker itself."""
        workers_map = dict(self.workers.items())
        index = children_index_from(tuple(workers_map.items()), include_visible=False)
        workers, below = workers_from(run, workers_map, index, self.agents)
        return index, workers, below

    def _read_rows(
        self,
        agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool,
    ) -> tuple[_Read, tuple[LiveUserAgent, ...], dict[UUID, dict[UUID, WorkerIdentity]]]:
        run = tuple(agent for agent in agents if agent in self.agents)
        index, workers, below = self._workers_of(run) if include_workers else _no_workers()
        every = tuple(dict.fromkeys((*run, *below)))
        hosted = self.writes.read_hosted(every)
        read = _Read(hosted, self._records(every, hosted), self._running_shells(every), index)
        rows = tuple(
            self._project_activity(
                agent,
                read,
                self.agents[agent],
                capabilities,
                include_schedules=include_schedules,
                include_shells=include_workers,
            )
            for agent in run
            if (found := hosted.get(agent)) is not None and found.active and agent in read.records
        )
        return read, rows, workers

    def _with_harness(
        self,
        identities: Mapping[UUID, WorkerIdentity],
        read: _Read,
        items: Mapping[UUID, tuple[BackgroundItem, ...]],
    ) -> tuple[dict[UUID, LiveDescendant], dict[UUID, tuple[LiveDescendant, ...]]]:
        """The worker Agents, and what each one's own harness runs below it."""
        workers: dict[UUID, LiveDescendant] = {}
        harness: dict[UUID, tuple[LiveDescendant, ...]] = {}
        for agent, identity in identities.items():
            hosted, record = read.hosted.get(agent), read.records.get(agent)
            if hosted is None or not hosted.active or record is None:
                continue
            worker = self._worker(agent, identity, record, hosted.runner, read.shells.get(agent, 0))
            work = items.get(agent, ())
            listed = worker
            if worker.active_shells_count and self.shell_rows is not None:
                shells = tuple(platform_shell(row) for row in self.shell_rows(agent))
                listed = worker.model_copy(update={"shells": shells})
            provenance = self.agents[agent]
            workers[agent] = with_harness_activity(listed, work, harness=provenance)
            harness[agent] = harness_descendants(work, harness=provenance, node=worker.node)
        return workers, harness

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

    def _worker(
        self,
        agent: UUID,
        identity: WorkerIdentity,
        record: AgentRecord,
        runner: Runner,
        shells: int,
    ) -> LiveDescendant:
        alias = self.alias_for(agent)
        reachable, working = self._foreground_state(agent, record.attached)
        key = (record, identity, runner, alias, shells, reachable, working)
        if (built := self._workers_built.get(agent)) is not None and built[0] == key:
            return built[1]
        platform = None if alias is None else record.schedules
        schedules = len(platform or ())
        is_active = working or shells > 0 or schedules > 0
        worker = LiveDescendant(
            agent=agent,
            alias=None if alias is None else str(alias),
            label=record.label_or(identity.label),
            status="running" if working else "idling",
            harness=self.agents[agent],
            node=self.writes.node.local_node,
            model=identity.model,
            last_active_at=record.last_activity,
            display_to_user=on_user_roster(
                born_displayed=identity.born_displayed, choice=record.choice
            ),
            active_schedules=platform or None,
            active_shells_count=shells,
            active_schedules_count=schedules,
            working=working,
            active=is_active,
            liveness=derive_state(reachable=reachable, working=working, active=is_active),
        )
        self._workers_built[agent] = (key, worker)
        return worker

    def _project_shells(
        self, agent: UUID, count: int, *, include_shells: bool
    ) -> tuple[tuple[LiveShell, ...], int]:
        if include_shells and count and self.shell_rows is not None:
            platform_shells = tuple(platform_shell(item) for item in self.shell_rows(agent))
            return platform_shells, len(platform_shells)
        return (), count

    def _parent(
        self, agent: UUID, workers: Mapping[UUID, WorkerIdentity] | None = None
    ) -> LiveAgentParent | None:
        identity = (self.workers if workers is None else workers).get(agent)
        if identity is None or identity.parent is None:
            return None
        alias = self.alias_for(identity.parent)
        return LiveAgentParent(agent=identity.parent, alias=None if alias is None else str(alias))

    def _nested_under(
        self, agent: UUID, workers: Mapping[UUID, WorkerIdentity] | None = None
    ) -> UUID | None:
        identity = (self.workers if workers is None else workers).get(agent)
        return None if identity is None else identity.nested_under

    def _project_activity(
        self,
        agent: UUID,
        read: _Read,
        harness: Harness,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool,
        workers: Mapping[UUID, WorkerIdentity] | None = None,
    ) -> LiveUserAgent:
        hosted, record = read.hosted[agent], read.records[agent]
        alias = self.alias_for(agent)
        node = self.writes.node.local_node
        capabilities = self._effective_capabilities(agent, hosted.runner, capabilities)
        reachable, working = self._foreground_state(agent, record.attached)
        platform_shells, shell_count = self._project_shells(
            agent, read.shells.get(agent, 0), include_shells=include_shells
        )
        schedules = record.schedules if include_schedules and alias is not None else None
        birth = None if self.birth_labels is None else self.birth_labels(agent)
        born_displayed = self.birth_displays is None or self.birth_displays(agent)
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
            chat_view=record.chat_view(born_displayed=born_displayed),
            alias=None if alias is None else str(alias),
            label=record.label_or(birth),
            parent=self._parent(agent, workers),
            host_model=self.models.get(agent),
            context_usage=self._context_reading(agent),
            active_schedules=schedules,
            shells=platform_shells or None,
            active_shells_count=shell_count,
            moving_to=hosted.moving_to,
            nested_under=self._nested_under(agent, workers),
            fork_source_agent=(
                None if self.birth_fork_sources is None else self.birth_fork_sources(agent)
            ),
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


def _no_workers() -> tuple[
    Mapping[UUID, Mapping[UUID, WorkerIdentity]],
    dict[UUID, dict[UUID, WorkerIdentity]],
    dict[UUID, WorkerIdentity],
]:
    return {}, {}, {}
