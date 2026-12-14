import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.api_contracts.agent_contract import Harness, parse_spawner_agent_id
from base.api_contracts.live_chat import LiveSubagent
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.schedules.owner_read import ScheduleReadRow, read_local_schedule_rows
from base.daemon.schedules.owner_read_store import ScheduleReadUnavailableError
from base.lm.harness.session import BackgroundItem, BackgroundKind
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    has_turn_schema,
    latest_turn,
    read_directory_activity,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerScopeCheck,
    OwnerTurnStatus,
)

from ..config import AgentConfig, DirectoryFacts, ManagedBirthFacts
from .chat_view import read_chat_view
from .operator_wire import ActiveSchedule, LiveOperations, LiveOperatorAgent, LiveOwnerModel

_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}

type LiveScheduleWork = Callable[[UUID, int], tuple[BackgroundItem, ...]]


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
    parent_alias = parse_spawner_agent_id(facts.spawner)
    parent = None if parent_alias is None else aliases.by_alias.get(parent_alias)
    if parent is None:
        return None
    return WorkerIdentity(
        parent,
        aliases.by_agent.get(entry.agent),
        facts.label,
        facts.display_to_user,
        entry.model,
        facts.last_active_at,
    )


def managed_worker(facts: ManagedBirthFacts, model: str | None) -> WorkerIdentity | None:
    if facts.parent is None:
        return None
    return WorkerIdentity(facts.parent, facts.alias, facts.label, facts.display_to_user, model)


@dataclass(frozen=True, slots=True)
class OperatorActivity:
    writes: OwnerLocalWrites
    agents: Mapping[UUID, Harness]
    aliases: LegacyAgentAliases | None
    schedule_work: LiveScheduleWork
    models: Mapping[UUID, LiveOwnerModel]
    workers: Mapping[UUID, WorkerIdentity]

    async def read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: OwnerScopeCheck,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveOperatorAgent | None:
        row = await asyncio.to_thread(
            self._read, agent, capabilities, authorize, include_schedules=include_schedules
        )
        if row is None:
            return None
        if include_schedules:
            native = self.schedule_work(agent, row.generation)
            schedules = _combine_schedules(row.active_schedules, native)
            row = row.model_copy(update={"active_schedules": schedules})
        if include_workers:
            return await asyncio.to_thread(self._with_workers, row)
        return row

    def _with_workers(self, row: LiveOperatorAgent) -> LiveOperatorAgent:
        identities = self._child_identities(row.agent)
        own_identity = self.workers.get(row.agent)
        if own_identity is not None:
            identities[row.agent] = own_identity
        workers = self._read_workers(identities, expected=(row.agent, row.generation))
        own_worker = workers.pop(row.agent, None)
        return row.model_copy(
            update={
                "subagents": tuple(workers.values()) or None,
                "worker": own_worker,
                "worker_parent": own_identity.parent if own_identity and own_worker else None,
            }
        )

    async def children(self, parent: UUID) -> tuple[LiveSubagent, ...]:
        return await asyncio.to_thread(self._children, parent)

    def _child_identities(self, parent: UUID) -> dict[UUID, WorkerIdentity]:
        return {
            agent: identity
            for agent, identity in tuple(self.workers.items())
            if identity.parent == parent and agent != parent
        }

    def _children(self, parent: UUID) -> tuple[LiveSubagent, ...]:
        return tuple(self._read_workers(self._child_identities(parent)).values())

    def _read_workers(
        self, identities: Mapping[UUID, WorkerIdentity], *, expected: tuple[UUID, int] | None = None
    ) -> dict[UUID, LiveSubagent]:
        def project(agent: UUID, conn: Connection, state: AuthorityState) -> LiveSubagent | None:
            generation = state.placement.generation
            if not state.writable or (
                expected is not None and agent == expected[0] and generation != expected[1]
            ):
                return None
            return self._worker(agent, identities[agent], conn, generation)

        agents = [agent for agent in identities if agent in self.agents]
        try:
            return {
                worker.agent: worker
                for worker in self.writes.read_roster_snapshots(agents, project)
            }
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
            return {}

    def _worker(
        self, agent: UUID, identity: WorkerIdentity, conn: Connection, generation: int
    ) -> LiveSubagent:
        activity = read_directory_activity(conn)
        turn = latest_turn(conn) if has_turn_schema(conn) else None
        running = (
            turn is not None
            and turn.generation == generation
            and turn.status is OwnerTurnStatus.RUNNING
        )
        last_active = identity.last_active_at
        if activity is not None:
            last_active = activity[1] if last_active is None else max(last_active, activity[1])
        return LiveSubagent(
            agent=agent,
            alias=None if identity.alias is None else str(identity.alias),
            label=identity.label,
            status="running" if running else "idling",
            harness=self.agents[agent],
            node=self.writes.node.local_node,
            model=identity.model,
            last_active_at=last_active,
            display_to_user=identity.display_to_user,
        )

    def _read(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: OwnerScopeCheck,
        *,
        include_schedules: bool,
    ) -> LiveOperatorAgent | None:
        harness = self.agents.get(agent)
        if harness is None:
            return None
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                return None
            alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
            generation = state.placement.generation
            node = self.writes.node.local_node
            return LiveOperatorAgent(
                agent=agent,
                generation=generation,
                harness=harness,
                node=node,
                capabilities=capabilities,
                chat_view=(
                    read_chat_view(conn, generation)
                    if any(
                        (
                            capabilities.set_chat_visibility,
                            capabilities.advance_chat_seen,
                            capabilities.mark_chat_unread,
                            capabilities.clear_chat_unread,
                        )
                    )
                    else None
                ),
                alias=None if alias is None else str(alias),
                owner_model=self.models.get(agent),
                active_schedules=(
                    _read_agent_schedules(conn, node, alias, generation)
                    if include_schedules and alias is not None
                    else None
                ),
            )


def _read_agent_schedules(
    conn: Connection, node: str, alias: int, generation: int
) -> tuple[ActiveSchedule, ...] | None:
    try:
        facts = read_local_schedule_rows(
            conn, machine=node, owner_agent_id=alias, generation=generation, paused=False
        )
        return tuple(item for row in facts.rows if (item := _active_platform_schedule(row)))
    except (ScheduleReadUnavailableError, SQLiteError, ValueError):
        return None


def _active_platform_schedule(row: ScheduleReadRow) -> ActiveSchedule | None:
    status = row.status
    if not row.enabled or status in ("completed", "cancelled"):
        return None
    return ActiveSchedule(
        id=row.id,
        external_id=None,
        source="platform",
        name=row.name,
        status=status,
        trigger_kind=row.trigger_kind,
        cron_expr=row.cron_expr,
        interval_seconds=row.interval_seconds,
        run_at=row.run_at,
        timezone=row.timezone,
        next_launch_at=row.next_launch_at,
    )


def _combine_schedules(
    platform: tuple[ActiveSchedule, ...] | None, native: tuple[BackgroundItem, ...]
) -> tuple[ActiveSchedule, ...] | None:
    if platform is None and not native:
        return None
    native_rows: dict[str, ActiveSchedule] = {}
    for index, item in enumerate(native):
        row = _native_schedule(index, item)
        native_rows[row.external_id or ""] = row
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
