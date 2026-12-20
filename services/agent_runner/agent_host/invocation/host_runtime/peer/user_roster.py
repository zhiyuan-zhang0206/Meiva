import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from base.api_contracts.live_chat import LiveAgentParent, LiveSubagent
from base.host.net.peer_exchange import PeerErrorReply
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .listener import PeerRoute
from .user_activity import UserActivity
from .user_wire import (
    USER_WORKERS_PEER_PATH,
    USER_WORKERS_REPLY_LIMIT,
    USER_WORKERS_REQUEST_LIMIT,
    LiveUserAgent,
    RosterFocus,
    UserWorkersReply,
    UserWorkersRequest,
    WorkerObservation,
)

_log = logging.getLogger(__name__)
_JSON = "application/json"


@dataclass(frozen=True, slots=True)
class AgentRoute:
    """Where one Agent is hosted: the node that answers for it."""

    agent: UUID
    audience: str


type ReadRosterActivity = Callable[[AgentRoute], Awaitable[LiveUserAgent | None]]


class ReadWorkerObservations(Protocol):
    async def __call__(self, *roots: UUID) -> tuple[WorkerObservation, ...]: ...


class ReadRemoteWorkerObservations(Protocol):
    async def __call__(
        self, target_node: str, roots: tuple[UUID, ...]
    ) -> tuple[WorkerObservation, ...]: ...


@dataclass(frozen=True, slots=True)
class UserWorkersPeer:
    node: str
    activity: UserActivity
    exchange: AgentMessagePeerExchange
    is_known_host: Callable[[str], bool]

    def route(self) -> PeerRoute:
        return PeerRoute(USER_WORKERS_PEER_PATH, self.receive, USER_WORKERS_REQUEST_LIMIT)

    async def query(
        self, target_node: str, roots: tuple[UUID, ...]
    ) -> tuple[WorkerObservation, ...]:
        if not roots or target_node == self.node:
            return ()
        payload = (
            UserWorkersRequest(sender_host=self.node, roots=roots).model_dump_json().encode("utf-8")
        )
        raw = await self.exchange.post_peer(
            target_node, USER_WORKERS_PEER_PATH, payload, limit=USER_WORKERS_REPLY_LIMIT
        )
        reply = UserWorkersReply.model_validate_json(raw)
        if any(item.worker.node != target_node for item in reply.workers):
            raise ValueError("User workers reply names another node")
        return reply.workers

    async def receive(self, raw: bytes) -> tuple[int, bytes, str]:
        if len(raw) > USER_WORKERS_REQUEST_LIMIT:
            return (
                413,
                PeerErrorReply(error="user workers request exceeds its limit")
                .model_dump_json()
                .encode(),
                _JSON,
            )
        try:
            request = UserWorkersRequest.model_validate_json(raw)
        except ValueError:
            return (
                400,
                PeerErrorReply(error="invalid user workers request").model_dump_json().encode(),
                _JSON,
            )
        if request.sender_host == self.node or not self.is_known_host(request.sender_host):
            return (
                403,
                PeerErrorReply(error="user workers sender is not another known host")
                .model_dump_json()
                .encode(),
                _JSON,
            )
        workers = await self.activity.children(*request.roots)
        body = UserWorkersReply(workers=workers).model_dump_json().encode("utf-8")
        if len(body) > USER_WORKERS_REPLY_LIMIT:
            return (
                503,
                PeerErrorReply(error="user workers reply exceeds its limit")
                .model_dump_json()
                .encode(),
                _JSON,
            )
        return 200, body, _JSON


def build_user_workers(
    node: str,
    activity: UserActivity,
    exchange: AgentMessagePeerExchange | None,
    is_known_host: Callable[[str], bool],
) -> UserWorkersPeer | None:
    if exchange is None:
        return None
    return UserWorkersPeer(node, activity, exchange, is_known_host)


async def _collect_rows(
    routes: Sequence[AgentRoute],
    read_activity: ReadRosterActivity,
    local: str,
    cutoff: float,
    remote_rows: Sequence[LiveUserAgent] = (),
) -> tuple[dict[UUID, LiveUserAgent], set[str]]:
    limits = {
        node: asyncio.Semaphore(8 if node == local else 4)
        for node in {route.audience for route in routes}
    }
    rows: list[LiveUserAgent] = list(remote_rows)
    incomplete: set[str] = set()
    completed: set[tuple[str, UUID]] = set()

    async def read(route: AgentRoute) -> None:
        try:
            async with limits[route.audience]:
                row = await read_activity(route)
        except (OSError, asyncio.CancelledError) as error:
            incomplete.add(route.audience)
            if isinstance(error, asyncio.CancelledError):
                raise
        else:
            completed.add((route.audience, route.agent))
            if row is not None:
                rows.append(row)

    try:
        async with asyncio.timeout_at(cutoff), asyncio.TaskGroup() as tasks:
            for route in routes:
                _ = tasks.create_task(read(route))
    except TimeoutError:
        for route in routes:
            if (route.audience, route.agent) not in completed:
                incomplete.add(route.audience)
        _log.debug("Roster query deadline reached with %d verified rows", len(rows))

    entries: dict[UUID, LiveUserAgent] = {}
    conflicts: set[UUID] = set()
    for row in rows:
        if row.agent in entries:
            conflicts.add(row.agent)
        entries[row.agent] = row
    return {agent: entries[agent] for agent in sorted(entries.keys() - conflicts)}, incomplete


def _known_nodes_by_agent(
    entries: dict[UUID, LiveUserAgent], local_children: tuple[WorkerObservation, ...]
) -> dict[UUID, str]:
    known: dict[UUID, str] = {agent: row.node for agent, row in entries.items()}
    for item in local_children:
        if item.worker.agent is not None:
            _ = known.setdefault(item.worker.agent, item.worker.node)
    for row in entries.values():
        for item in _host_observations(row):
            if item.worker.agent is not None:
                _ = known.setdefault(item.worker.agent, item.worker.node)
    return known


def _next_remote_queries(
    peer_nodes: frozenset[str],
    known_by_node: dict[UUID, str],
    queried: set[tuple[str, UUID]],
) -> dict[str, tuple[UUID, ...]]:
    pending: dict[str, tuple[UUID, ...]] = {}
    for node in sorted(peer_nodes):
        roots = tuple(
            agent
            for agent, host in known_by_node.items()
            if host != node and (node, agent) not in queried
        )
        if roots:
            pending[node] = roots
            queried.update((node, agent) for agent in roots)
    return pending


async def _fetch_remote_round(
    pending: dict[str, tuple[UUID, ...]],
    remote_children: ReadRemoteWorkerObservations,
    cutoff: float,
) -> list[WorkerObservation]:
    round_rows: list[WorkerObservation] = []

    async def fetch(node: str, roots: tuple[UUID, ...]) -> None:
        try:
            rows = await remote_children(node, roots)
        except (OSError, SQLiteError, ValueError):
            _log.debug("Remote worker observation unavailable for peer %s", node)
            return
        round_rows.extend(rows)

    try:
        async with asyncio.timeout_at(cutoff), asyncio.TaskGroup() as tasks:
            for node, roots in pending.items():
                _ = tasks.create_task(fetch(node, roots))
    except TimeoutError:
        _log.debug("Remote worker observation deadline reached")
    return round_rows


async def _collect_remote_children(
    peer_nodes: frozenset[str],
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
    remote_children: ReadRemoteWorkerObservations,
    cutoff: float,
) -> tuple[WorkerObservation, ...]:
    known_by_node = _known_nodes_by_agent(entries, local_children)
    collected: list[WorkerObservation] = []
    queried: set[tuple[str, UUID]] = set()
    for _ in range(len(peer_nodes) + 1):
        pending = _next_remote_queries(peer_nodes, known_by_node, queried)
        if not pending:
            break
        round_rows = await _fetch_remote_round(pending, remote_children, cutoff)
        discovered = False
        for item in round_rows:
            collected.append(item)
            if item.worker.agent is not None and item.worker.agent not in known_by_node:
                known_by_node[item.worker.agent] = item.worker.node
                discovered = True
        if not discovered:
            break
    return tuple(collected)


async def _collect_local_children(
    entries: dict[UUID, LiveUserAgent],
    local: str,
    local_children: ReadWorkerObservations,
    cutoff: float,
) -> tuple[WorkerObservation, ...]:
    roots = dict.fromkeys(
        root
        for row in entries.values()
        if row.node != local
        for root in (
            row.agent,
            *(
                item.worker.agent
                for item in _host_observations(row)
                if item.worker.agent is not None
            ),
        )
    )
    if not roots:
        return ()
    try:
        async with asyncio.timeout_at(cutoff):
            return await local_children(*roots)
    except TimeoutError:
        _log.debug("Roster worker observation deadline reached")
        return ()


async def collect_roster(
    local: str,
    routes: Sequence[AgentRoute],
    read_activity: ReadRosterActivity,
    local_children: ReadWorkerObservations,
    deadline: float,
    *,
    remote_rows: Mapping[str, Sequence[LiveUserAgent]] | None = None,
    failed_nodes: set[str] | None = None,
    remote_children: ReadRemoteWorkerObservations | None = None,
    peer_nodes: frozenset[str] = frozenset(),
) -> tuple[dict[UUID, LiveUserAgent], tuple[WorkerObservation, ...], set[str]]:
    cutoff = asyncio.get_running_loop().time() + deadline
    remote_peers = peer_nodes - {local}
    has_remote = bool(remote_peers) or any(route.audience != local for route in routes)
    reserve = min(0.2, deadline / 5) if has_remote else 0
    entries, incomplete = await _collect_rows(
        routes,
        read_activity,
        local,
        cutoff - reserve,
        [row for rows in (remote_rows or {}).values() for row in rows],
    )
    incomplete |= failed_nodes or set()
    children = await _collect_local_children(entries, local, local_children, cutoff)
    if remote_children is not None and remote_peers:
        remote_obs = await _collect_remote_children(
            remote_peers, entries, children, remote_children, cutoff
        )
        children = (*children, *remote_obs)
    return entries, children, incomplete


def _host_observations(row: LiveUserAgent) -> tuple[WorkerObservation, ...]:
    if row.worker_observations is not None:
        return tuple(item for item in row.worker_observations if item.worker.node == row.node)
    return tuple(
        WorkerObservation(parent=row.agent, worker=child)
        for child in row.subagents or ()
        if child.source == "platform" and child.agent is not None and child.node == row.node
    )


def _worker_children(
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
) -> dict[UUID, dict[UUID, LiveSubagent]]:
    children: dict[UUID, dict[UUID, LiveSubagent]] = {}
    observations = (
        *local_children,
        *(item for row in entries.values() for item in _host_observations(row)),
    )
    for item in observations:
        child = item.worker
        if child.agent is not None and child.agent != item.parent and child.agent not in entries:
            children.setdefault(item.parent, {})[child.agent] = child
    for agent, row in entries.items():
        if (
            row.parent is not None
            and row.parent.agent != agent
            and row.worker is not None
            and row.worker.agent == agent
            and row.worker.node == row.node
        ):
            children.setdefault(row.parent.agent, {})[agent] = row.worker
    return children


def _is_active_worker(worker: LiveSubagent) -> bool:
    return not worker.display_to_user and (
        worker.status == "running"
        or max(
            worker.active_shells_count,
            worker.active_schedules_count,
            worker.active_workers_count,
        )
        > 0
    )


def _active_worker_ids(
    hidden: dict[UUID, LiveSubagent], parents: defaultdict[UUID, set[UUID]]
) -> set[UUID]:
    active = {agent for agent, worker in hidden.items() if _is_active_worker(worker)}
    pending = list(active)
    while pending:
        for parent in parents[pending.pop()]:
            if parent in hidden and parent not in active:
                active.add(parent)
                pending.append(parent)
    return active


def _worker_order(worker: LiveSubagent) -> tuple[bool, float, str]:
    recent = worker.last_active_at or worker.started_at
    identity = str(worker.agent) if worker.agent is not None else (worker.external_id or "")
    return (
        worker.status == "running",
        float("-inf") if recent is None else recent.timestamp(),
        identity,
    )


def _active_children(
    children: dict[UUID, dict[UUID, LiveSubagent]],
) -> dict[UUID, tuple[LiveSubagent, ...]]:
    hidden: dict[UUID, LiveSubagent] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if worker.agent is not None and not worker.display_to_user:
                hidden[worker.agent] = worker
                parents[worker.agent].add(parent)
    active = _active_worker_ids(hidden, parents)
    grouped: defaultdict[UUID, list[LiveSubagent]] = defaultdict(list)
    for agent in active:
        worker = hidden[agent]
        count = worker.active_workers_count + sum(
            child in active for child in children.get(agent, {})
        )
        worker = worker.model_copy(update={"active_workers_count": count})
        for parent in parents[agent]:
            grouped[parent].append(worker)
    return {
        parent: tuple(sorted(workers, key=_worker_order, reverse=True))
        for parent, workers in grouped.items()
    }


def _visible_entry(
    agent: UUID,
    row: LiveUserAgent,
    children: Mapping[UUID, Mapping[UUID, LiveSubagent]],
    active: Mapping[UUID, tuple[LiveSubagent, ...]],
) -> dict[str, object]:
    value = row.model_dump(mode="json", exclude={"worker", "subagents", "worker_observations"})
    platform_workers = active.get(agent, ())
    harness_workers = tuple(
        child
        for child in row.subagents or ()
        if child.source == "harness" and _is_active_worker(child)
    )
    workers = tuple(sorted((*platform_workers, *harness_workers), key=_worker_order, reverse=True))
    if workers:
        value["subagents"] = [child.model_dump(mode="json") for child in workers]
    if agent in children or harness_workers or value.get("active_workers_count") is not None:
        value["active_workers_count"] = len(workers)
    return value


def roster_parent_links(
    entries: Mapping[UUID, LiveUserAgent],
    observations: Sequence[WorkerObservation],
) -> dict[UUID, UUID]:
    parents = {
        item.worker.agent: item.parent for item in observations if item.worker.agent is not None
    }
    parents.update(
        (agent, row.parent.agent) for agent, row in entries.items() if row.parent is not None
    )
    return parents


def lineage_end(agent: UUID, parents: Mapping[UUID, UUID], stop: set[UUID]) -> UUID | None:
    """First ancestor in stop, or the first UUID whose own parent is unknown."""
    seen = {agent}
    current = parents.get(agent)
    while current is not None and current not in seen:
        if current in stop or current not in parents:
            return current
        seen.add(current)
        current = parents[current]
    return None


def lineage_links(roots: Sequence[UUID], parents: Mapping[UUID, UUID]) -> dict[UUID, UUID]:
    links: dict[UUID, UUID] = {}
    for root in roots:
        current = root
        while current in parents and current not in links:
            parent = parents[current]
            links[current] = parent
            current = parent
    return links


def visible_roster(
    entries: dict[UUID, LiveUserAgent],
    local_children: tuple[WorkerObservation, ...],
    *,
    focus: RosterFocus | None = None,
    parent_links: Mapping[UUID, UUID] | None = None,
) -> list[dict[str, object]]:
    children = _worker_children(entries, local_children)
    active = _active_children(children)
    listed = {
        agent: row
        for agent, row in entries.items()
        if row.worker is None
        or row.worker.display_to_user
        or (focus is not None and focus.matches(agent, row.alias))
    }
    visible_ids = set(listed)
    parents = roster_parent_links(entries, local_children) if parent_links is None else parent_links
    visible: list[dict[str, object]] = []
    for agent, row in listed.items():
        value = _visible_entry(agent, row, children, active)
        nearest = lineage_end(agent, parents, visible_ids)
        if nearest is None or nearest not in visible_ids:
            _ = value.pop("parent", None)
        elif row.parent is None or row.parent.agent != nearest:
            parent_row = listed.get(nearest)
            alias = None if parent_row is None else parent_row.alias
            value["parent"] = LiveAgentParent(agent=nearest, alias=alias).model_dump(mode="json")
        visible.append(value)
    return visible
