import asyncio
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import (
    derive_state,
)
from base.api_contracts.conversation.live_chat import (
    ActiveSchedule,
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
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.roster_filter import (
    add_hidden_ancestors,
    not_focused,
    prune_idle_workers,
    select_cold_candidates,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, RosterFlags, Runner

_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}

_SCHEDULE_KINDS = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112

type LiveScheduleWork = Callable[[UUID], Awaitable[tuple[BackgroundItem, ...]]]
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

    @property
    def above(self) -> tuple[UUID, ...]:
        """Every Agent this one is linked under, whether or not the link takes effect."""
        return tuple(one for one in (self.parent, self.nested_under) if one is not None)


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
        items: dict[UUID, tuple[BackgroundItem, ...]] = {}
        wanted = (
            {row.agent for row in rows} if include_schedules or include_workers else set[UUID]()
        )
        for agent in wanted | {one for found in workers.values() for one in found}:
            items[agent] = await self.schedule_work(agent)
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
            schedules = _combine_schedules(row.active_schedules, harness_items)
            row = row.model_copy(update={"active_schedules": schedules})
        if not include_workers:
            return row
        harness_shells = _harness_shells(harness_items, harness=row.harness)
        combined_shells = (*(row.shells or ()), *harness_shells)
        own_descendants = _harness_descendants(harness_items, harness=row.harness, node=row.node)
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
                "active_shells_count": row.active_shells_count + len(harness_shells),
                "has_live_background": _has_turn(harness_items),
                "descendants": own_descendants or None,
                "worker_observations": _observations(below, harness, identities) or None,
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
            identities = _below(roots, index)
            hosted = self.writes.read_hosted(tuple(identities))
            return identities, _Read(
                hosted,
                self._records(tuple(identities), hosted),
                self._running_shells(identities),
                index,
            )

        identities, found = await asyncio.to_thread(read)
        items = {agent: await self.schedule_work(agent) for agent in identities}
        workers, harness = self._with_harness(identities, found, items)
        return _observations(workers, harness, identities)

    def _children_index(
        self, *, include_visible: bool = False
    ) -> Mapping[UUID, Mapping[UUID, WorkerIdentity]]:
        return _children_index_from(tuple(self.workers.items()), include_visible=include_visible)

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
        state = str(self.writes.node.agent_state_dir)
        return select_cold_candidates(
            agents_seq,
            above_map={agent: item.above for agent, item in workers_map.items()},
            born_displayed={agent: item.born_displayed for agent, item in workers_map.items()},
            local_harnesses=self.agents,
            hosted=hosted,
            roster_flags=roster_flags,
            shells=shells,
            running_turn_id=self.running_turn_id,
            is_focused=is_focused,
            versions=self.writes.changes.versions(
                [f"{state}/{agent}/agent.db" for agent in agents_seq]
            ),
            heard_from=self.writes.changes.heard_from(),
            keep_hidden=keep_hidden,
        )

    async def _hydrate_skipped_with_work(
        self,
        skipped_host: Sequence[UUID],
        workers_map: Mapping[UUID, WorkerIdentity],
        hosted: Mapping[UUID, Hosted],
        records: dict[UUID, AgentRecord],
    ) -> dict[UUID, tuple[BackgroundItem, ...]]:
        skipped_items: dict[UUID, tuple[BackgroundItem, ...]] = {}
        late_needed: set[UUID] = set()
        for agent in skipped_host:
            found_items = await self.schedule_work(agent)
            if found_items:
                skipped_items[agent] = found_items
                late_needed.add(agent)
        if late_needed:
            add_hidden_ancestors(
                late_needed,
                {agent: item.above for agent, item in workers_map.items()},
                {agent: item.born_displayed for agent, item in workers_map.items()},
                hosted,
            )
            late_list = [agent for agent in late_needed if agent not in records]
            if late_list:
                records.update(await asyncio.to_thread(self._records, late_list, hosted))
        return skipped_items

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
        index = _children_index_from(tuple(workers_map.items()), include_visible=False)
        workers_by_listed, below_listed = _workers_from(run, workers_map, index, self.agents)
        active_listed = tuple(
            agent
            for agent in run
            if (found := hosted.get(agent)) is not None and found.active and agent in records
        )
        roots = select_roots(birth, nested, active_listed, hosted)
        remote_identities = _below(roots, index) if roots else {}
        local_set = set(local_agents)
        missing = tuple(
            dict.fromkeys(
                agent
                for agent in (*below_listed, *remote_identities)
                if agent not in records and agent not in local_set
            )
        )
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
            hosted, birth, nested, records, read, rows, workers_by_listed, remote_identities
        )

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

        def prepare() -> tuple[
            Mapping[UUID, Hosted],
            dict[UUID, UUID],
            dict[UUID, UUID],
            dict[UUID, WorkerIdentity],
            dict[UUID, AgentRecord],
            Mapping[UUID, int],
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
            return hosted, birth, nested, workers_map, recs, shells, skipped_host

        hosted, birth, nested, workers_map, records, shells, skipped_host = await asyncio.to_thread(
            prepare
        )
        items = await self._hydrate_skipped_with_work(skipped_host, workers_map, hosted, records)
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
        wanted: set[UUID] = {row.agent for row in prepared.rows}
        for found in prepared.workers_by_listed.values():
            wanted.update(agent for agent in found if agent in prepared.records)
        wanted.update(agent for agent in prepared.remote_identities if agent in prepared.records)
        for agent in wanted:
            if agent not in items:
                items[agent] = await self.schedule_work(agent)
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
            _observations(remote_workers, remote_harness, prepared.remote_identities)
            if remote_workers or remote_harness
            else ()
        )
        return RosterPassData(
            agents, workers, prepared.birth, prepared.nested, prepared.hosted, prepared.records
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
        index = _children_index_from(tuple(workers_map.items()), include_visible=False)
        workers, below = _workers_from(run, workers_map, index, self.agents)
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
                shells = tuple(_platform_shell(row) for row in self.shell_rows(agent))
                listed = worker.model_copy(update={"shells": shells})
            provenance = self.agents[agent]
            workers[agent] = _with_harness_activity(listed, work, harness=provenance)
            harness[agent] = _harness_descendants(work, harness=provenance, node=worker.node)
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
            platform_shells = tuple(_platform_shell(item) for item in self.shell_rows(agent))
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


def _children_index_from(
    entries: Sequence[tuple[UUID, WorkerIdentity]], *, include_visible: bool
) -> Mapping[UUID, Mapping[UUID, WorkerIdentity]]:
    children: defaultdict[UUID, dict[UUID, WorkerIdentity]] = defaultdict(dict)
    for agent, identity in entries:
        if include_visible or not identity.born_displayed:
            for above in identity.above:
                children[above][agent] = identity
    return children


def _workers_from(
    run: Sequence[UUID],
    workers_map: Mapping[UUID, WorkerIdentity],
    index: Mapping[UUID, Mapping[UUID, WorkerIdentity]],
    agents: Mapping[UUID, Harness],
) -> tuple[dict[UUID, dict[UUID, WorkerIdentity]], dict[UUID, WorkerIdentity]]:
    workers = {agent: _below((agent,), index) for agent in run}
    below = {
        one: identity
        for found in workers.values()
        for one, identity in found.items()
        if one in agents
    }
    # A worker's own row entry is built from its identity, also when nothing is above it here.
    below |= {agent: identity for agent in run if (identity := workers_map.get(agent)) is not None}
    return workers, below


def _below(
    roots: tuple[UUID, ...], children: Mapping[UUID, Mapping[UUID, WorkerIdentity]]
) -> dict[UUID, WorkerIdentity]:
    found: dict[UUID, WorkerIdentity] = {}
    visited = set(roots)
    pending = list(roots)
    while pending:
        for agent, identity in children.get(pending.pop(), {}).items():
            if agent not in visited:
                found[agent] = identity
                visited.add(agent)
                pending.append(agent)
    return found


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
