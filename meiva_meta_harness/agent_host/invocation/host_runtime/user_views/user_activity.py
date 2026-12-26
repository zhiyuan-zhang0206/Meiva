import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveDescendant,
    LiveHostModel,
    LiveOperations,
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
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.harness_projection import (
    harness_descendants,
    platform_shell,
    with_harness_activity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.models import (
    LiveScheduleWork as LiveScheduleWork,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.models import (
    RosterPassData as RosterPassData,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.models import (
    RosterRead,
    WarmRosterPass,
    WorkerKey,
    no_workers,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.models import (
    WorkerIdentity as WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.models import (
    worker_identity as worker_identity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.projection import (
    build_live_user_agent,
    build_worker_descendant,
    foreground_state,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.roster_filter import (
    children_index_from,
    select_cold_candidates,
    worker_observations,
    workers_below,
    workers_from,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.roster_filter import (
    not_focused as not_focused,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.roster_pass import (
    build_prepared_roster,
    complete_row,
    db_path_list,
    finish_roster_pass,
    hydrate_schedule_work,
    read_bridge_bindings,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.activity.warm_pass import (
    warm_attached_ids,
    warm_pass_matches,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    EMPTY_SCHEDULE_RUNTIME,
    AgentRecord,
    ScheduleRuntimeState,
    read_record,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, RosterFlags, Runner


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
    schedule_runtime: Callable[[UUID], ScheduleRuntimeState] | None = field(
        default=None, kw_only=True
    )
    records: RosterCache[AgentRecord] = field(
        default_factory=RosterCache[AgentRecord], init=False, repr=False, compare=False
    )
    _workers_built: dict[UUID, tuple[WorkerKey, LiveDescendant]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _db_paths: dict[UUID, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _warm_pass: list[WarmRosterPass | None] = field(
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
        read: RosterRead,
        workers: Mapping[UUID, WorkerIdentity] | None,
        *,
        include_schedules: bool,
        include_workers: bool,
        prune_idle: bool = False,
        keep_hidden: frozenset[UUID] = frozenset(),
    ) -> LiveUserAgent:
        return complete_row(
            row,
            items,
            read,
            workers,
            own_identity=self.workers.get(row.agent),
            with_harness=self._with_harness,
            include_schedules=include_schedules,
            include_workers=include_workers,
            prune_idle=prune_idle,
            keep_hidden=keep_hidden,
        )

    async def records_of(self, agents: Sequence[UUID]) -> dict[UUID, AgentRecord]:
        """What each database says; an Agent this Host does not have, or without one, is absent."""

        def read() -> dict[UUID, AgentRecord]:
            return self._records(agents, self.writes.read_hosted(agents))

        return await asyncio.to_thread(read)

    async def children(
        self, *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]:
        def read() -> tuple[dict[UUID, WorkerIdentity], RosterRead]:
            index = self._children_index(include_visible=include_visible)
            identities = workers_below(roots, index)
            hosted = self.writes.read_hosted(tuple(identities))
            records = self._records(tuple(identities), hosted)
            bindings = read_bridge_bindings(self.has_bridge_binding, identities, records)
            return identities, RosterRead(
                hosted,
                records,
                self._running_shells(identities),
                index,
                bindings,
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

    def _schedule_runtime(self, agent: UUID) -> ScheduleRuntimeState:
        return (
            EMPTY_SCHEDULE_RUNTIME
            if self.schedule_runtime is None
            else self.schedule_runtime(agent)
        )

    def _has_running_schedule(self, agent: UUID) -> bool:
        return bool(self._schedule_runtime(agent).running_ids)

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
        paths = db_path_list(
            agents_seq, state_dir=self.writes.node.agent_state_dir, cache=self._db_paths
        )
        return select_cold_candidates(
            agents_seq,
            workers=workers_map,
            local_harnesses=self.agents,
            hosted=hosted,
            roster_flags=roster_flags,
            shells=shells,
            running_turn_id=self.running_turn_id,
            is_focused=is_focused,
            versions=self.writes.changes.versions(paths),
            heard_from=self.writes.changes.heard_from(),
            keep_hidden=keep_hidden,
            has_running_schedule=self._has_running_schedule,
        )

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
        seq_after = self.writes.changes.seq
        if seq_after != warm.seq or dict(items) != warm.items:
            return None
        if self.has_bridge_binding is not None and (attached_ids := warm_attached_ids(warm)):
            bridge_bindings = await asyncio.to_thread(
                read_bridge_bindings, self.has_bridge_binding, attached_ids, warm.result.records
            )
        else:
            bridge_bindings = {}
        matched = warm_pass_matches(
            warm,
            seq=seq_after,
            local_tuple=local_tuple,
            capabilities=capabilities,
            items=items,
            running_turn_id=self.running_turn_id,
            running_shells=self._running_shells,
            context_usage=self.context_usage,
            models=self.models,
            workers=self.workers,
            bridge_bindings=bridge_bindings,
        )
        return warm.result if matched else None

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
        items = await hydrate_schedule_work(
            candidates,
            skipped_host,
            workers_map,
            hosted,
            records,
            schedule_work=self.schedule_work,
            read_records=self._records,
        )
        # Keep `build_prepared_roster` off the event loop: it can check bridge bindings in host.db
        # and fetch worker records absent from `local_agents`.
        prepared = await asyncio.to_thread(
            build_prepared_roster,
            local_agents,
            capabilities,
            hosted,
            birth,
            nested,
            workers_map,
            records,
            shells,
            local_harnesses=self.agents,
            read_records=self._records,
            has_bridge_binding=self.has_bridge_binding,
            project_activity=lambda agent, read, harness, caps, wmap: self._project_activity(
                agent,
                read,
                harness,
                caps,
                include_schedules=True,
                include_shells=True,
                workers=wmap,
            ),
            select_listed=select_listed,
            select_roots=select_roots,
        )
        if prepared.missing_external:
            items.update(await self.schedule_work(prepared.missing_external))

        def store_warm(warm: WarmRosterPass) -> None:
            self._warm_pass[0] = warm

        return finish_roster_pass(
            prepared,
            items,
            complete=lambda row, wmap: self._complete(
                row,
                items,
                prepared.read,
                wmap,
                include_schedules=True,
                include_workers=True,
                prune_idle=True,
                keep_hidden=keep_hidden,
            ),
            with_harness=self._with_harness,
            keep_hidden=keep_hidden,
            can_cache=can_cache,
            seq_before=seq_before,
            local_tuple=local_tuple,
            schedule_agents=(*candidates, *skipped_host),
            capabilities=capabilities,
            running_turn_id=self.running_turn_id,
            shells=shells,
            context_usage=self.context_usage,
            models=self.models,
            workers=self.workers,
            store_warm=store_warm,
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
    ) -> tuple[RosterRead, tuple[LiveUserAgent, ...], dict[UUID, dict[UUID, WorkerIdentity]]]:
        run = tuple(agent for agent in agents if agent in self.agents)
        index, workers, below = self._workers_of(run) if include_workers else no_workers()
        every = tuple(dict.fromkeys((*run, *below)))
        hosted = self.writes.read_hosted(every)
        records = self._records(every, hosted)
        bindings = read_bridge_bindings(self.has_bridge_binding, every, records)
        read = RosterRead(hosted, records, self._running_shells(every), index, bindings)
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
        read: RosterRead,
        items: Mapping[UUID, tuple[BackgroundItem, ...]],
    ) -> tuple[dict[UUID, LiveDescendant], dict[UUID, tuple[LiveDescendant, ...]]]:
        """The worker Agents, and what each one's own harness runs below it."""
        workers: dict[UUID, LiveDescendant] = {}
        harness: dict[UUID, tuple[LiveDescendant, ...]] = {}
        for agent, identity in identities.items():
            hosted, record = read.hosted.get(agent), read.records.get(agent)
            if hosted is None or not hosted.active or record is None:
                continue
            worker = self._worker(
                agent,
                identity,
                record,
                hosted.runner,
                read.shells.get(agent, 0),
                bridge_binding=read.bridge_bindings.get(agent),
            )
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

    def _worker(
        self,
        agent: UUID,
        identity: WorkerIdentity,
        record: AgentRecord,
        runner: Runner,
        shells: int,
        *,
        bridge_binding: bool | None,
    ) -> LiveDescendant:
        alias = self.alias_for(agent)
        reachable, working = foreground_state(
            agent,
            record.attached,
            bridge_binding=bridge_binding,
            running_turn_id=self.running_turn_id,
        )
        sched_rt = self._schedule_runtime(agent)
        key = (record, identity, runner, alias, shells, reachable, working, sched_rt)
        if (built := self._workers_built.get(agent)) is not None and built[0] == key:
            return built[1]
        worker = build_worker_descendant(
            agent,
            identity,
            record,
            alias=alias,
            shells=shells,
            reachable=reachable,
            working=working,
            harness=self.agents[agent],
            node=self.writes.node.local_node,
            schedule_runtime=sched_rt,
        )
        self._workers_built[agent] = (key, worker)
        return worker

    def _project_activity(
        self,
        agent: UUID,
        read: RosterRead,
        harness: Harness,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_shells: bool,
        workers: Mapping[UUID, WorkerIdentity] | None = None,
    ) -> LiveUserAgent:
        return build_live_user_agent(
            agent,
            read,
            harness,
            capabilities,
            include_schedules=include_schedules,
            include_shells=include_shells,
            node=self.writes.node.local_node,
            workers=self.workers if workers is None else workers,
            alias_for=self.alias_for,
            models=self.models,
            shell_rows=self.shell_rows,
            birth_labels=self.birth_labels,
            birth_displays=self.birth_displays,
            birth_fork_sources=self.birth_fork_sources,
            context_usage=self.context_usage,
            running_turn_id=self.running_turn_id,
            has_workspace=self.has_workspace,
            last_contact=self.last_contact,
            schedule_runtime=self._schedule_runtime(agent),
        )
