import asyncio
import logging
from collections.abc import Awaitable, Callable
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import ClusterTrust
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .operator_wire import (
    LiveOperatorAgent,
    OperatorPeerGrant,
    WorkerObservation,
    require_operator_scope,
)

_log = logging.getLogger(__name__)
type ReadRosterActivity = Callable[
    [OperatorPeerGrant, ClusterTrust, PlacementPrefix], Awaitable[LiveOperatorAgent | None]
]


class ReadWorkerObservations(Protocol):
    async def __call__(
        self, *roots: UUID, membership_verified: bool = False
    ) -> tuple[WorkerObservation, ...]: ...


def _read_routes(
    writes: OwnerLocalWrites, grants: list[OperatorPeerGrant]
) -> tuple[ClusterTrust, dict[UUID, PlacementPrefix]]:
    trust = writes.read_membership_snapshot()
    routes: dict[UUID, PlacementPrefix] = {}
    for agent in dict.fromkeys(grant.agent for grant in grants):
        try:
            routes[agent], _ = writes.read_route_evidence(agent)
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError) as error:
            _log.debug("Roster route unavailable for agent %s: %s", agent, type(error).__name__)
    return trust, routes


def _eligible_routes(
    grants: list[OperatorPeerGrant], routes: dict[UUID, PlacementPrefix]
) -> list[tuple[OperatorPeerGrant, PlacementPrefix]]:
    eligible: list[tuple[OperatorPeerGrant, PlacementPrefix]] = []
    for grant in grants:
        if (target := routes.get(grant.agent)) is None:
            continue
        try:
            require_operator_scope(grant, target, "capabilities")
        except ValueError as error:
            _log.debug("Roster scope refused for agent %s: %s", grant.agent, error)
        else:
            eligible.append((grant, target))
    return eligible


async def _collect_rows(
    routes: list[tuple[OperatorPeerGrant, PlacementPrefix]],
    trust: ClusterTrust,
    read_activity: ReadRosterActivity,
    local: str,
    cutoff: float,
) -> tuple[dict[UUID, LiveOperatorAgent], set[str]]:
    limits = {
        node: asyncio.Semaphore(8 if node == local else 4)
        for node in {grant.audience for grant, _ in routes}
    }
    rows: list[LiveOperatorAgent] = []
    incomplete: set[str] = set()
    completed: set[tuple[str, UUID]] = set()

    async def read(grant: OperatorPeerGrant, target: PlacementPrefix) -> None:
        try:
            async with limits[grant.audience]:
                row = await read_activity(grant, trust, target)
        except (OSError, asyncio.CancelledError) as error:
            incomplete.add(grant.audience)
            if isinstance(error, asyncio.CancelledError):
                raise
        else:
            completed.add((grant.audience, grant.agent))
            if row is not None:
                rows.append(row)

    try:
        async with asyncio.timeout_at(cutoff), asyncio.TaskGroup() as tasks:
            for grant, target in routes:
                _ = tasks.create_task(read(grant, target))
    except TimeoutError:
        for grant, _ in routes:
            if (grant.audience, grant.agent) not in completed:
                incomplete.add(grant.audience)
        _log.debug("Roster query deadline reached with %d verified rows", len(rows))

    entries: dict[UUID, LiveOperatorAgent] = {}
    conflicts: set[UUID] = set()
    for row in rows:
        if row.agent in entries:
            conflicts.add(row.agent)
        entries[row.agent] = row
    return {agent: entries[agent] for agent in sorted(entries.keys() - conflicts)}, incomplete


async def collect_roster(
    writes: OwnerLocalWrites,
    grants: tuple[OperatorPeerGrant, ...],
    read_activity: ReadRosterActivity,
    local_children: ReadWorkerObservations,
    deadline: float,
) -> tuple[dict[UUID, LiveOperatorAgent], tuple[WorkerObservation, ...], set[str]]:
    local = writes.node.local_node
    eligible = [grant for grant in grants if grant.ingress == local and "timeline" in grant.actions]
    if not eligible:
        return {}, (), set()

    cutoff = asyncio.get_running_loop().time() + deadline
    async with asyncio.timeout_at(cutoff):
        trust, placements = await asyncio.to_thread(_read_routes, writes, eligible)
    routes = _eligible_routes(eligible, placements)
    reserve = min(0.2, deadline / 5) if any(grant.audience != local for grant, _ in routes) else 0
    entries, incomplete = await _collect_rows(routes, trust, read_activity, local, cutoff - reserve)
    roots = dict.fromkeys(
        root
        for row in entries.values()
        if row.node != local
        for root in (row.agent, *(item.worker.agent for item in row.worker_observations or ()))
    )
    children: tuple[WorkerObservation, ...] = ()
    if roots:
        try:
            async with asyncio.timeout_at(cutoff):
                children = await local_children(*roots, membership_verified=True)
        except TimeoutError:
            _log.debug("Roster worker observation deadline reached")
    return entries, children, incomplete
