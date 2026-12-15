import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.api_contracts.live_chat import LiveSubagent
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
    check_signature,
)
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .listener import PeerRoute
from .operator_activity import OperatorActivity
from .operator_wire import (
    LiveOperatorAgent,
    OperatorPeerGrant,
    WorkerObservation,
    require_operator_scope,
)

_log = logging.getLogger(__name__)
OPERATOR_WORKERS_PEER_PATH = "/owner-local/operator-workers"
OPERATOR_WORKERS_REQUEST_LIMIT = 64 << 10
OPERATOR_WORKERS_REPLY_LIMIT = 1 << 20
_MAX_REQUEST_AGE = timedelta(seconds=30)
_MAX_FUTURE_SKEW = timedelta(seconds=5)
_JSON = "application/json"

type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type _Signature = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
type ReadRosterActivity = Callable[
    [OperatorPeerGrant, ClusterTrust, PlacementPrefix], Awaitable[LiveOperatorAgent | None]
]


class ReadWorkerObservations(Protocol):
    async def __call__(
        self, *roots: UUID, membership_verified: bool = False
    ) -> tuple[WorkerObservation, ...]: ...


class ReadRemoteWorkerObservations(Protocol):
    async def __call__(
        self, target_node: str, trust: ClusterTrust, roots: tuple[UUID, ...]
    ) -> tuple[WorkerObservation, ...]: ...


class _WorkersWire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class OperatorWorkersRequest(_WorkersWire):
    domain: Literal["meiva.operator-workers.request.v1"] = "meiva.operator-workers.request.v1"
    cluster: Annotated[str, Field(min_length=1, max_length=128)]
    membership: _Digest
    sender: Annotated[str, Field(min_length=1, max_length=128)]
    audience: Annotated[str, Field(min_length=1, max_length=128)]
    nonce: _Digest
    issued_at: AwareDatetime
    roots: tuple[UUID7, ...]


class OperatorWorkersReply(_WorkersWire):
    domain: Literal["meiva.operator-workers.reply.v1"] = "meiva.operator-workers.reply.v1"
    request: _Digest
    workers: tuple[WorkerObservation, ...]


class SignedOperatorWorkers(_WorkersWire):
    payload: str
    signature: _Signature


@dataclass(frozen=True, slots=True)
class OperatorWorkersPeer:
    node: str
    read_trust: Callable[[], ClusterTrust]
    activity: OperatorActivity
    exchange: AgentMessagePeerExchange
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    clock: Callable[[], datetime]

    def route(self) -> PeerRoute:
        return PeerRoute(OPERATOR_WORKERS_PEER_PATH, self.receive, OPERATOR_WORKERS_REQUEST_LIMIT)

    async def query(
        self, target_node: str, trust: ClusterTrust, roots: tuple[UUID, ...]
    ) -> tuple[WorkerObservation, ...]:
        if not roots or target_node == self.node:
            return ()
        request = OperatorWorkersRequest(
            cluster=trust.cluster_id,
            membership=trust.revision.digest,
            sender=self.node,
            audience=target_node,
            nonce=body_digest(self.nonce().encode()),
            issued_at=self.clock(),
            roots=roots,
        )
        payload = request.wire()
        signed = SignedOperatorWorkers(
            payload=payload.decode(), signature=self.sign(payload).hex()
        ).wire()
        raw = await self.exchange.post_peer(
            target_node, OPERATOR_WORKERS_PEER_PATH, signed, limit=OPERATOR_WORKERS_REPLY_LIMIT
        )
        return _verify_workers_reply(raw, payload, target_node, trust)

    async def receive(self, raw: bytes) -> tuple[int, bytes, str]:
        try:
            payload, request = await self._authenticate_request(raw)
        except ValueError as exc:
            if str(exc) == "too_large":
                return 413, b'{"error":"operator workers request exceeds its limit"}', _JSON
            return 403, b'{"error":"operator workers proof refused"}', _JSON
        except (NotCurrentOwnerError, OSError, SQLiteError):
            return 403, b'{"error":"operator workers proof refused"}', _JSON
        workers = await self.activity.children(*request.roots, membership_verified=True)
        reply_bytes = OperatorWorkersReply(request=body_digest(payload), workers=workers).wire()
        signed = SignedOperatorWorkers(
            payload=reply_bytes.decode(), signature=self.sign(reply_bytes).hex()
        ).wire()
        if len(signed) > OPERATOR_WORKERS_REPLY_LIMIT:
            return 503, b'{"error":"operator workers reply exceeds its limit"}', _JSON
        return 200, signed, _JSON

    async def _authenticate_request(self, raw: bytes) -> tuple[bytes, OperatorWorkersRequest]:
        if len(raw) > OPERATOR_WORKERS_REQUEST_LIMIT:
            raise ValueError("too_large")
        envelope = SignedOperatorWorkers.model_validate_json(raw)
        if envelope.wire() != raw:
            raise PeerContractError("Operator workers request is not canonical")
        payload = envelope.payload.encode()
        request = OperatorWorkersRequest.model_validate_json(payload)
        trust = await asyncio.to_thread(self.read_trust)
        now = self.clock()
        if (
            request.wire() != payload
            or request.cluster != trust.cluster_id
            or request.membership != trust.revision.digest
            or request.audience != self.node
            or request.sender == self.node
            or not -_MAX_FUTURE_SKEW <= now - request.issued_at <= _MAX_REQUEST_AGE
        ):
            raise PeerContractError("Operator workers request is outside this cluster")
        check_signature(
            trust.verify,
            trust.require_active(request.sender),
            payload,
            bytes.fromhex(envelope.signature),
        )
        return payload, request


def _verify_workers_reply(
    raw: bytes, payload: bytes, target_node: str, trust: ClusterTrust
) -> tuple[WorkerObservation, ...]:
    envelope = SignedOperatorWorkers.model_validate_json(raw)
    if envelope.wire() != raw:
        raise PeerContractError("Operator workers reply is not canonical")
    reply_bytes = envelope.payload.encode()
    check_signature(
        trust.verify,
        trust.require_active(target_node),
        reply_bytes,
        bytes.fromhex(envelope.signature),
    )
    reply = OperatorWorkersReply.model_validate_json(reply_bytes)
    if reply.wire() != reply_bytes or reply.request != body_digest(payload):
        raise PeerContractError("Operator workers reply does not match the request")
    if any(item.worker.node != target_node for item in reply.workers):
        raise PeerContractError("Operator workers reply names another node")
    return reply.workers


def build_operator_workers(
    node: str,
    writes: OwnerLocalWrites,
    activity: OperatorActivity,
    transport: tuple[AgentMessagePeerExchange, Callable[[bytes], bytes]] | None,
    nonce: Callable[[], str] | None,
    clock: Callable[[], datetime],
) -> OperatorWorkersPeer | None:
    if transport is None or nonce is None:
        return None
    exchange, sign = transport
    return OperatorWorkersPeer(
        node, writes.read_membership_snapshot, activity, exchange, sign, nonce, clock
    )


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


def _known_nodes_by_agent(
    entries: dict[UUID, LiveOperatorAgent], local_children: tuple[WorkerObservation, ...]
) -> dict[UUID, str]:
    known: dict[UUID, str] = {agent: row.node for agent, row in entries.items()}
    for item in local_children:
        _ = known.setdefault(item.worker.agent, item.worker.node)
    for row in entries.values():
        for item in row.worker_observations or ():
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
            for agent, owner in known_by_node.items()
            if owner != node and (node, agent) not in queried
        )
        if roots:
            pending[node] = roots
            queried.update((node, agent) for agent in roots)
    return pending


async def _fetch_remote_round(
    pending: dict[str, tuple[UUID, ...]],
    trust: ClusterTrust,
    remote_children: ReadRemoteWorkerObservations,
    cutoff: float,
) -> list[WorkerObservation]:
    round_rows: list[WorkerObservation] = []

    async def fetch(node: str, roots: tuple[UUID, ...]) -> None:
        try:
            rows = await remote_children(node, trust, roots)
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
    entries: dict[UUID, LiveOperatorAgent],
    local_children: tuple[WorkerObservation, ...],
    trust: ClusterTrust,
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
        round_rows = await _fetch_remote_round(pending, trust, remote_children, cutoff)
        discovered = False
        for item in round_rows:
            collected.append(item)
            if item.worker.agent not in known_by_node:
                known_by_node[item.worker.agent] = item.worker.node
                discovered = True
        if not discovered:
            break
    return tuple(collected)


async def _collect_local_children(
    entries: dict[UUID, LiveOperatorAgent],
    local: str,
    local_children: ReadWorkerObservations,
    cutoff: float,
) -> tuple[WorkerObservation, ...]:
    roots = dict.fromkeys(
        root
        for row in entries.values()
        if row.node != local
        for root in (row.agent, *(item.worker.agent for item in row.worker_observations or ()))
    )
    if not roots:
        return ()
    try:
        async with asyncio.timeout_at(cutoff):
            return await local_children(*roots, membership_verified=True)
    except TimeoutError:
        _log.debug("Roster worker observation deadline reached")
        return ()


async def collect_roster(
    writes: OwnerLocalWrites,
    grants: tuple[OperatorPeerGrant, ...],
    read_activity: ReadRosterActivity,
    local_children: ReadWorkerObservations,
    deadline: float,
    *,
    remote_children: ReadRemoteWorkerObservations | None = None,
    peer_nodes: frozenset[str] = frozenset(),
) -> tuple[dict[UUID, LiveOperatorAgent], tuple[WorkerObservation, ...], set[str]]:
    local = writes.node.local_node
    eligible = [grant for grant in grants if grant.ingress == local and "timeline" in grant.actions]
    if not eligible:
        return {}, (), set()
    cutoff = asyncio.get_running_loop().time() + deadline
    async with asyncio.timeout_at(cutoff):
        trust, placements = await asyncio.to_thread(_read_routes, writes, eligible)
    routes = _eligible_routes(eligible, placements)
    remote_peers = peer_nodes - {local}
    has_remote = bool(remote_peers) or any(grant.audience != local for grant, _ in routes)
    reserve = min(0.2, deadline / 5) if has_remote else 0
    entries, incomplete = await _collect_rows(routes, trust, read_activity, local, cutoff - reserve)
    children = await _collect_local_children(entries, local, local_children, cutoff)
    if remote_children is not None and remote_peers:
        remote_obs = await _collect_remote_children(
            remote_peers, entries, children, trust, remote_children, cutoff
        )
        children = (*children, *remote_obs)
    return entries, children, incomplete


def _owner_observations(row: LiveOperatorAgent) -> tuple[WorkerObservation, ...]:
    if row.worker_observations is not None:
        return tuple(item for item in row.worker_observations if item.worker.node == row.node)
    return tuple(
        WorkerObservation(parent=row.agent, worker=child)
        for child in row.subagents or ()
        if child.node == row.node
    )


def _worker_children(
    entries: dict[UUID, LiveOperatorAgent],
    local_children: tuple[WorkerObservation, ...],
) -> dict[UUID, dict[UUID, LiveSubagent]]:
    children: dict[UUID, dict[UUID, LiveSubagent]] = {}
    observations = (
        *local_children,
        *(item for row in entries.values() for item in _owner_observations(row)),
    )
    for item in observations:
        child = item.worker
        if child.agent != item.parent and child.agent not in entries:
            children.setdefault(item.parent, {})[child.agent] = child
    for agent, row in entries.items():
        if (
            row.worker_parent is not None
            and row.worker_parent != agent
            and row.worker is not None
            and row.worker.agent == agent
            and row.worker.node == row.node
        ):
            children.setdefault(row.worker_parent, {})[agent] = row.worker
    return children


def _active_worker_ids(
    hidden: dict[UUID, LiveSubagent], parents: defaultdict[UUID, set[UUID]]
) -> set[UUID]:
    active = {
        agent
        for agent, worker in hidden.items()
        if worker.status == "running"
        or max(
            worker.active_shells_count, worker.active_schedules_count, worker.active_workers_count
        )
        > 0
    }
    pending = list(active)
    while pending:
        for parent in parents[pending.pop()]:
            if parent in hidden and parent not in active:
                active.add(parent)
                pending.append(parent)
    return active


def _worker_order(worker: LiveSubagent) -> tuple[bool, float, UUID]:
    recent = worker.last_active_at
    return (
        worker.status == "running",
        float("-inf") if recent is None else recent.timestamp(),
        worker.agent,
    )


def _active_children(
    children: dict[UUID, dict[UUID, LiveSubagent]],
) -> dict[UUID, tuple[LiveSubagent, ...]]:
    hidden: dict[UUID, LiveSubagent] = {}
    parents: defaultdict[UUID, set[UUID]] = defaultdict(set)
    for parent, workers in children.items():
        for worker in workers.values():
            if not worker.display_to_user:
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


def visible_roster(
    entries: dict[UUID, LiveOperatorAgent],
    local_children: tuple[WorkerObservation, ...],
    *,
    external_agents: Sequence[Mapping[str, object]] = (),
) -> list[dict[str, object]]:
    children = _worker_children(entries, local_children)
    active = _active_children(children)
    visible: list[dict[str, object]] = []
    for agent, row in entries.items():
        if row.worker is not None and not row.worker.display_to_user:
            continue
        value = row.model_dump(
            mode="json",
            exclude={
                "worker",
                "worker_parent",
                "subagents",
                "worker_observations",
                "harness_workers_count",
            },
        )
        parent = entries.get(row.worker_parent) if row.worker_parent is not None else None
        if parent is not None and parent.agent != agent and parent.alias is not None:
            value["parent_alias"] = parent.alias
        workers = active.get(agent, ())
        if workers:
            value["subagents"] = [child.model_dump(mode="json") for child in workers]
        if agent in children or row.harness_workers_count:
            value["active_workers_count"] = len(workers) + row.harness_workers_count
        visible.append(value)
    for ext_row in external_agents:
        visible.append(dict(ext_row))
    return visible
