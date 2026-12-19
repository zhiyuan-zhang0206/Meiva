import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter, ValidationError

from base.agents.inbox.host_write import (
    NotCurrentHostError,
)
from base.agents.incarnation.host_sdk import RESTART_REQUEST_LIMIT
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.agent_roster import RosterAgent, read_roster_rows
from base.api_contracts.live_chat import AgentRosterPage
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
)
from base.daemon.health import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostRoute,
    RosterCache,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ..config import NodeConfig
from ..registry_store import read_archived_parents
from .directory import PeerDirectory
from .operator_activity import OperatorActivity, WorkerIdentity, inactive_parent_links
from .operator_roster import (
    AgentRoute,
    OperatorWorkersPeer,
    ReadExternalRosterRows,
    ReadRemoteWorkerObservations,
    ReadWorkerObservations,
    build_operator_workers,
    collect_roster,
    external_roster_roots,
    lineage_end,
    lineage_links,
    roster_parent_links,
    visible_roster,
)
from .operator_wire import (
    MAX_OPERATOR_REPLY,
    MAX_OPERATOR_REQUEST,
    OPERATOR_AGENTS_PATH,
    OPERATOR_LINEAGE_PATH,
    OPERATOR_PEER_PATH,
    OPERATOR_ROSTER_PATH,
    LiveOperations,
    LiveOperatorAgent,
    OperatorAction,
    OperatorReply,
    PeerAgentsReply,
    PeerDirectoryReply,
    PeerDirectoryRequest,
    PeerHostedAgent,
    PeerLineageReply,
    PeerLineageRequest,
    PeerOperatorRequest,
    PeerRosterReply,
    RosterFocus,
    ScopedOperatorCall,
    WorkerObservation,
    live_operations,
)

type JSONAnswer = tuple[int, bytes, str]
type ReadAgentRows = Callable[[], Awaitable[tuple[RosterAgent, ...]]]
type ApplyOperator = Callable[[OperatorAction, UUID, bytes, HostScopeCheck], Awaitable[JSONAnswer]]


class ReadActivity(Protocol):
    async def __call__(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: HostScopeCheck,
        *,
        include_schedules: bool,
        include_workers: bool = False,
        trust: ClusterTrust | None = None,
    ) -> LiveOperatorAgent | None: ...


_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_CONTENT = "application/json"
_EXCHANGE_TIMEOUT = 5.0
_LINEAGE_BATCH = 1_024
_UNAVAILABLE: JSONAnswer = (
    503,
    b'{"error":"operator peer unavailable; operation outcome may be unconfirmed"}',
    _JSON_CONTENT,
)
_NOT_FOUND: JSONAnswer = (
    404,
    b'{"error":"agent is not hosted on any cluster node"}',
    _JSON_CONTENT,
)
NOT_HOSTED_HERE = "agent is not hosted on this node"
_NOT_HOME = "not_home"
_PEER_REFUSED: JSONAnswer = (403, b'{"error":"operator peer refused"}', _JSON_CONTENT)
_PLACEMENT_CHANGED: JSONAnswer = (
    409,
    b'{"error":"operator placement has changed"}',
    _JSON_CONTENT,
)


class OperatorReplyVerificationError(PeerContractError):
    pass


# meiva:note
# The authorization of an operator action applied on `local` for a call that entered the cluster
# on `ingress` (the local node itself for a local caller): both nodes are active members and
# `local` still hosts the Agent writably.
def placement_scope(ingress: str, local: str) -> HostScopeCheck:
    def authorize(trust: ClusterTrust, state: AuthorityState) -> None:
        _ = trust.require_active(ingress)
        _ = trust.require_active(local)
        if not state.writable or state.host_node != local:
            raise NotCurrentHostError("operator placement changed during authorization")

    return authorize


@dataclass(frozen=True, slots=True)
class OperatorRelay:
    """Serves the frontend's operator calls for Agents hosted on any cluster node.

    A peer is trusted when its request carries the cluster token (checked by the peer listener) and
    names a node the signed membership lists as active; no per-Agent authorization exists.
    """

    writes: HostLocalWrites
    apply: ApplyOperator
    local_agents: Callable[[], Sequence[UUID]]
    exchange: AgentMessagePeerExchange | None
    now: Callable[[], datetime]
    activity: ReadActivity
    local_children: ReadWorkerObservations
    roster_deadline: float = 3.5
    remote_children: ReadRemoteWorkerObservations | None = None
    peer_nodes: frozenset[str] = frozenset()
    external_rows: ReadExternalRosterRows | None = None
    directory: PeerDirectory | None = None
    workers: Mapping[UUID, WorkerIdentity] = field(default_factory=dict[UUID, WorkerIdentity])
    agent_rows: ReadAgentRows | None = None
    unlisted_parents: Mapping[UUID, UUID] = field(default_factory=dict[UUID, UUID])
    placements: RosterCache[HostRoute] = field(default_factory=RosterCache[HostRoute], init=False)

    def __post_init__(self) -> None:
        if self.directory is None and self.exchange is not None:
            directory = PeerDirectory(self.exchange, self.writes.node.local_node, self.peer_nodes)
            object.__setattr__(self, "directory", directory)

    def _remote_hosts(self) -> frozenset[str]:
        return self.peer_nodes - {self.writes.node.local_node}

    def _member_scope(self, ingress: str) -> HostScopeCheck:
        return placement_scope(ingress, self.writes.node.local_node)

    def _hosted_here(self, agent: UUID) -> bool:
        return agent in self.local_agents()

    async def _remote(
        self, route: AgentRoute, action: OperatorAction, values: dict[str, JsonValue]
    ) -> OperatorReply:
        return await self._remote_exchange(route, action, values)

    async def _post(
        self, node: str, path: str, body: bytes, *, request_limit: int = MAX_OPERATOR_REQUEST
    ) -> bytes:
        if self.exchange is None:
            raise ConnectionError("operator relay has no enrolled peer exchange")
        if len(body) > request_limit:
            raise ValueError("operator relay request exceeds its limit")
        async with asyncio.timeout(_EXCHANGE_TIMEOUT):
            return await self.exchange.post_peer(node, path, body, limit=MAX_OPERATOR_REPLY)

    async def _remote_exchange(
        self, route: AgentRoute, action: OperatorAction, values: dict[str, JsonValue]
    ) -> OperatorReply:
        outgoing = PeerOperatorRequest(
            ingress=self.writes.node.local_node,
            agent=route.agent,
            action=action,
            values=values,
        ).wire()
        reply = await self._post(
            route.audience,
            OPERATOR_PEER_PATH,
            outgoing,
            request_limit=_action_request_limit(action),
        )
        try:
            return OperatorReply.model_validate_json(reply)
        except ValueError as error:
            raise OperatorReplyVerificationError("operator reply could not be verified") from error

    async def scoped(self, raw: bytes) -> JSONAnswer:
        try:
            call = ScopedOperatorCall.model_validate_json(raw)
            if call.values.get("agent") != str(call.agent):
                return 400, b'{"error":"operator request targets a different Agent"}', _JSON_CONTENT
        except ValueError:
            return 400, b'{"error":"invalid operator request"}', _JSON_CONTENT
        raw_values = canonical_json(dict[str, object](call.values))
        answer = await self.forward(call.action, call.agent, raw_values)
        if answer is not None:
            return answer
        if not self._hosted_here(call.agent):
            return _NOT_FOUND
        return await self._apply_here(call.action, call.agent, raw_values)

    async def _apply_here(self, action: OperatorAction, agent: UUID, raw: bytes) -> JSONAnswer:
        local = self.writes.node.local_node
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements((agent,)))
        )
        if not any(p.host_node == local for p in placements):
            return _PLACEMENT_CHANGED
        try:
            return await self.apply(action, agent, raw, self._member_scope(local))
        except NotCurrentHostError:
            return _PLACEMENT_CHANGED

    async def forward(
        self,
        action: OperatorAction,
        agent: UUID,
        raw: bytes,
    ) -> JSONAnswer | None:
        """None when the Agent is hosted here (the local handler answers); else the peer's answer."""
        if self._hosted_here(agent) or self.exchange is None:
            return None
        try:
            return await self._forward_remote(action, agent, raw)
        except NotCurrentHostError:
            if action == "workspace_files":
                return 409, b'{"code":"file_generation_changed"}', _JSON_CONTENT
            return _UNAVAILABLE
        except OperatorReplyVerificationError:
            return _PEER_REFUSED if action == "workspace_files" else _UNAVAILABLE
        except (OSError, SQLiteError, ValueError):
            return _UNAVAILABLE

    async def _forward_remote(
        self,
        action: OperatorAction,
        agent: UUID,
        raw: bytes,
        *,
        refreshed: bool = False,
    ) -> JSONAnswer | None:
        directory = self.directory
        if directory is None:
            return None
        route = self._route(agent)
        unreachable: set[str] = set()
        if route is None:
            unreachable = await directory.refresh()
            route = self._route(agent)
            refreshed = True
        if route is None:
            return _UNAVAILABLE if unreachable else None
        values = _JSON_OBJECT.validate_json(raw)
        answer = await self._remote(route, action, values)
        if _stale_route(answer) and agent in directory.homes and not refreshed:
            directory.forget(agent)
            return await self._forward_remote(action, agent, raw, refreshed=True)
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    def _route(self, agent: UUID) -> AgentRoute | None:
        home = None if self.directory is None else self.directory.homes.get(agent)
        return None if home is None else AgentRoute(agent, home.node)

    async def live_roster(self, raw: bytes) -> JSONAnswer:
        try:
            focus = _roster_focus(raw)
        except ValueError:
            return 400, b'{"error":"operator live roster takes only a focus"}', _JSON_CONTENT
        try:
            trust = await asyncio.to_thread(self.writes.read_membership_snapshot)
            routes = self._listed(await self._local_routes(), focus)
            remote, failed = await self._peer_rosters(focus)
            current, local_children, incomplete = await collect_roster(
                self.writes.node.local_node,
                trust,
                routes,
                self._activity,
                self.local_children,
                self.roster_deadline,
                remote_rows=remote,
                failed_nodes=failed,
                remote_children=self.remote_children,
                peer_nodes=self.peer_nodes,
            )
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        external, external_children = await self._external_roster()
        observations = (*local_children, *external_children)
        parents = await self._roster_parents(current, observations, external_roster_roots(external))
        agents = visible_roster(
            current,
            observations,
            external_agents=external,
            focus=focus,
            parent_links=parents,
        )
        roster = AgentRosterPage[dict[str, object]](
            agents=tuple(agents), incomplete=tuple(sorted(incomplete))
        )
        return 200, canonical_json(roster.model_dump(mode="json")), _JSON_CONTENT

    def _local_parent_links(self) -> dict[UUID, UUID]:
        return dict(self.unlisted_parents) | {
            agent: identity.parent for agent, identity in tuple(self.workers.items())
        }

    async def _roster_parents(
        self,
        current: dict[UUID, LiveOperatorAgent],
        observations: tuple[WorkerObservation, ...],
        external: tuple[UUID, ...],
    ) -> dict[UUID, UUID]:
        parents = self._local_parent_links() | roster_parent_links(current, observations)
        peers = self._remote_hosts()
        if self.exchange is None or not peers:
            return parents
        present = set(current) | set(external)
        queried: set[UUID] = set()
        try:
            async with asyncio.timeout(self.roster_deadline / 5):
                while (
                    missing := {
                        end
                        for agent in current
                        if (end := lineage_end(agent, parents, present)) is not None
                    }
                    - present
                    - queried
                ):
                    batch = tuple(sorted(missing)[:_LINEAGE_BATCH])
                    queried.update(batch)
                    request = PeerLineageRequest(
                        ingress=self.writes.node.local_node, agents=batch
                    ).wire()
                    async with asyncio.TaskGroup() as tasks:
                        queries = [
                            tasks.create_task(self._peer_lineage(node, request, batch))
                            for node in peers
                        ]
                        for done in asyncio.as_completed(queries):
                            parents = (await done) | parents
        except TimeoutError:
            _RELAY_LOG.debug("Roster lineage read reached its deadline")
        return parents

    async def _peer_lineage(
        self, node: str, request: bytes, missing: tuple[UUID, ...]
    ) -> dict[UUID, UUID]:
        try:
            raw = await self._post(node, OPERATOR_LINEAGE_PATH, request)
            reply = PeerLineageReply.model_validate_json(raw)
        except (OSError, ValueError):
            # An unreachable or refusing peer adds no lineage; its roster rows still supply direct edges.
            return {}
        return lineage_links(missing, reply.parents)

    async def receive_lineage(self, raw: bytes) -> JSONAnswer:
        if len(raw) > MAX_OPERATOR_REQUEST:
            return _PEER_REFUSED
        try:
            request = PeerLineageRequest.model_validate_json(raw)
            trust = await asyncio.to_thread(self.writes.read_membership_snapshot)
            _ = trust.require_active(request.ingress)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _PEER_REFUSED
        if request.ingress == self.writes.node.local_node:
            return _PEER_REFUSED
        links = lineage_links(request.agents, self._local_parent_links())
        body = PeerLineageReply(parents=links).wire()
        return (200, body, _JSON_CONTENT) if len(body) <= MAX_OPERATOR_REPLY else _UNAVAILABLE

    async def warm(self) -> None:
        """Read every local placement once, so the first roster after a start is cheap too."""
        _ = await self._local_routes()

    async def _local_routes(self) -> list[AgentRoute]:
        local = self.writes.node.local_node
        agents = tuple(self.local_agents())
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements(agents, self.placements))
        )
        return [AgentRoute(p.agent, local) for p in placements if p.host_node == local]

    # meiva:note
    # The roster's own rows: every local Agent except hidden workers, which reach the roster as
    # their parent's worker observations instead. A host carries thousands of finished hidden
    # workers; reading each one's activity row overran the roster deadline, so the local node
    # reported itself incomplete in its own answer. The operator's focus is listed even if hidden.
    def _listed(self, routes: list[AgentRoute], focus: RosterFocus | None) -> list[AgentRoute]:
        def listed(agent: UUID) -> bool:
            identity = self.workers.get(agent)
            if identity is None or identity.display_to_user:
                return True
            return focus is not None and focus.matches(agent, identity.alias)

        return [route for route in routes if listed(route.agent)]

    async def _peer_rosters(
        self, focus: RosterFocus | None
    ) -> tuple[dict[str, tuple[LiveOperatorAgent, ...]], set[str]]:
        rosters: dict[str, tuple[LiveOperatorAgent, ...]] = {}
        failed: set[str] = set()
        request = PeerDirectoryRequest(ingress=self.writes.node.local_node, focus=focus).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(self.roster_deadline):
                    raw = await self._post(node, OPERATOR_ROSTER_PATH, request)
                reply = PeerRosterReply[object].model_validate_json(raw)
            except (OSError, ValueError, TimeoutError):
                failed.add(node)
                return
            if reply.node != node:
                failed.add(node)
                return
            rows: list[LiveOperatorAgent] = []
            for index, raw_row in enumerate(reply.agents, start=1):
                try:
                    row = LiveOperatorAgent.model_validate_json(json.dumps(raw_row))
                except ValidationError as error:
                    _RELAY_LOG.warning("Peer %s skipped live roster row %d: %s", node, index, error)
                    continue
                if row.node != node:
                    failed.add(node)
                    return
                rows.append(row)
            rosters[node] = tuple(rows)

        if self.exchange is not None:
            async with asyncio.TaskGroup() as tasks:
                for node in sorted(self._remote_hosts()):
                    _ = tasks.create_task(ask(node))
        return rosters, failed

    async def peer_agent_rows(self) -> tuple[dict[str, tuple[RosterAgent, ...]], set[str]]:
        """Every peer's own operator roster rows, each peer bounded by the roster deadline."""
        rows: dict[str, tuple[RosterAgent, ...]] = {}
        failed: set[str] = set()
        request = PeerDirectoryRequest(ingress=self.writes.node.local_node).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(self.roster_deadline):
                    raw = await self._post(node, OPERATOR_AGENTS_PATH, request)
                reply = PeerAgentsReply[object].model_validate_json(raw)
            except (OSError, ValueError, TimeoutError) as error:
                _RELAY_LOG.warning("Peer %s did not list its agents: %r", node, error)
                failed.add(node)
                return
            if reply.node == node:
                rows[node] = tuple(
                    row
                    for _, row in read_roster_rows(
                        reply.agents, lambda issue: _RELAY_LOG.warning("Peer %s %s", node, issue)
                    )
                )
            else:
                _RELAY_LOG.warning("Peer %s listed its agents as %s", node, reply.node)
                failed.add(node)

        if self.exchange is not None:
            async with asyncio.TaskGroup() as tasks:
                for node in sorted(self._remote_hosts()):
                    _ = tasks.create_task(ask(node))
        return rows, failed

    async def receive_agents(self, raw: bytes) -> JSONAnswer:
        if await self._member(raw) is None or self.agent_rows is None:
            return _PEER_REFUSED
        try:
            rows = await self.agent_rows()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
            return _agents_failed(f"agent rows unavailable: {error}")
        reply = PeerAgentsReply[RosterAgent](node=self.writes.node.local_node, agents=rows).wire()
        if len(reply) > MAX_OPERATOR_REPLY:
            return _agents_failed(f"{len(rows)} agent rows exceed the reply limit")
        return 200, reply, _JSON_CONTENT

    async def _external_roster(
        self,
    ) -> tuple[tuple[Mapping[str, object], ...], tuple[WorkerObservation, ...]]:
        if self.external_rows is None:
            return (), ()
        try:
            rows = tuple(await asyncio.to_thread(self.external_rows))
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            _RELAY_LOG.debug("External roster rows unavailable for the live roster")
            return (), ()
        roots = external_roster_roots(rows)
        if roots:
            try:
                async with asyncio.timeout(self.roster_deadline):
                    return rows, await self.local_children(*roots, membership_verified=False)
            except (NotCurrentHostError, OSError, SQLiteError, ValueError):
                _RELAY_LOG.debug("External roster worker observations unavailable")
        return rows, ()

    async def _activity(self, route: AgentRoute, trust: ClusterTrust) -> LiveOperatorAgent | None:
        try:
            return await self.activity(
                route.agent,
                live_operations(),
                self._member_scope(self.writes.node.local_node),
                include_schedules=True,
                include_workers=True,
                trust=trust,
            )
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    async def _member(self, raw: bytes) -> tuple[PeerDirectoryRequest, ClusterTrust] | None:
        """The calling peer's node, when the signed membership lists it as another active node."""
        try:
            if len(raw) > MAX_OPERATOR_REQUEST:
                return None
            request = PeerDirectoryRequest.model_validate_json(raw)
            trust = await asyncio.to_thread(self.writes.read_membership_snapshot)
            _ = trust.require_active(request.ingress)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return None
        if request.ingress == self.writes.node.local_node:
            return None
        return request, trust

    async def receive_directory(self, raw: bytes) -> JSONAnswer:
        if await self._member(raw) is None:
            return _PEER_REFUSED
        try:
            routes = await self._local_routes()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        reply = PeerDirectoryReply(
            node=self.writes.node.local_node,
            agents=tuple(PeerHostedAgent(agent=r.agent) for r in routes),
        )
        return 200, reply.wire(), _JSON_CONTENT

    async def receive_roster(self, raw: bytes) -> JSONAnswer:
        member = await self._member(raw)
        if member is None:
            return _PEER_REFUSED
        request, trust = member
        try:
            routes = self._listed(await self._local_routes(), request.focus)
            rows = await asyncio.gather(
                *(self._peer_row(route, request.ingress, trust) for route in routes)
            )
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        reply = PeerRosterReply[LiveOperatorAgent](
            node=self.writes.node.local_node, agents=tuple(row for row in rows if row is not None)
        ).wire()
        if len(reply) > MAX_OPERATOR_REPLY:
            return _UNAVAILABLE
        return 200, reply, _JSON_CONTENT

    async def _peer_row(
        self, route: AgentRoute, ingress: str, trust: ClusterTrust
    ) -> LiveOperatorAgent | None:
        try:
            return await self.activity(
                route.agent,
                live_operations(),
                self._member_scope(ingress),
                include_schedules=True,
                include_workers=True,
                trust=trust,
            )
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    async def receive(self, raw: bytes) -> JSONAnswer:
        local = self.writes.node.local_node
        try:
            call = PeerOperatorRequest.model_validate_json(raw)
            if len(raw) > _action_request_limit(call.action):
                return 413, b'{"error":"operator relay request exceeds its limit"}', _JSON_CONTENT
            trust = await asyncio.to_thread(self.writes.read_membership_snapshot)
            _ = trust.require_active(call.ingress)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _PEER_REFUSED
        if call.ingress == local:
            return _PEER_REFUSED
        try:
            _, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, call.agent)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _not_home(None)
        if target.host_node != local:
            return _not_home(target.host_node)
        status, body, _ = await self.apply(
            call.action,
            call.agent,
            canonical_json(dict[str, object](call.values)),
            self._member_scope(call.ingress),
        )
        try:
            values = _JSON_OBJECT.validate_json(body)
            response = OperatorReply.model_validate({"status": status, "values": values}).wire()
        except ValueError:
            return _UNAVAILABLE
        if len(response) > MAX_OPERATOR_REPLY:
            return _UNAVAILABLE
        return 200, response, _JSON_CONTENT


# meiva:note
# The peer's answer says the directory's route was stale and nothing was applied: the peer is not
# the Agent's host (`not_home`; an older peer says only `NOT_HOSTED_HERE`). It refuses before it
# applies the action, so the relay refreshes the directory and asks once more.
def _stale_route(answer: OperatorReply) -> bool:
    return answer.status == 404 and (
        answer.values.get("code") == _NOT_HOME or answer.values.get("error") == NOT_HOSTED_HERE
    )


def _not_home(host_node: str | None) -> JSONAnswer:
    values: dict[str, JsonValue] = {
        "error": NOT_HOSTED_HERE,
        "code": _NOT_HOME,
        "host_node": host_node,
    }
    return 200, OperatorReply(status=404, values=values).wire(), _JSON_CONTENT


def _roster_focus(raw: bytes) -> RosterFocus | None:
    """`{}`, or `{"focus": "<alias>"}` / `{"focus": "<agent UUID>"}` for the Agent being opened."""
    parameters = _JSON_OBJECT.validate_json(raw)
    if parameters == {}:
        return None
    match parameters:
        case {"focus": str() as value} if len(parameters) == 1:
            if value.isascii() and value.isdigit():
                return RosterFocus(alias=value)
            return RosterFocus(agent=parse_agent_uuid(value))
        case _:
            raise ValueError("operator live roster takes only a focus")


def configure_operator_relay(
    config: NodeConfig,
    writes: HostLocalWrites,
    local_agents: Callable[[], Sequence[UUID]],
    apply: ApplyOperator,
    activity: OperatorActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    remote_children: ReadRemoteWorkerObservations | None = None,
    external_rows: ReadExternalRosterRows | None = None,
    directory: PeerDirectory | None = None,
    agent_rows: ReadAgentRows | None = None,
    unlisted_parents: Mapping[UUID, UUID] | None = None,
) -> OperatorRelay:
    peer_nodes: frozenset[str] = (
        frozenset(config.peer.endpoints) if config.peer is not None else frozenset()
    )
    return OperatorRelay(
        writes,
        apply,
        local_agents,
        exchange,
        now,
        activity.read,
        activity.children,
        remote_children=remote_children,
        peer_nodes=peer_nodes,
        external_rows=external_rows,
        directory=directory,
        workers=activity.workers,
        agent_rows=agent_rows,
        unlisted_parents=unlisted_parents or {},
    )


async def configure_operator_peers(
    config: NodeConfig,
    writes: HostLocalWrites,
    local_agents: Callable[[], Sequence[UUID]],
    apply: ApplyOperator,
    activity: OperatorActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    external_rows: ReadExternalRosterRows | None = None,
    directory: PeerDirectory | None = None,
    agent_rows: ReadAgentRows | None = None,
) -> tuple[OperatorWorkersPeer | None, OperatorRelay]:
    archived = await asyncio.to_thread(
        read_archived_parents, writes.node.node_database, timeout_s=writes.node.timeout_s
    )
    workers = build_operator_workers(config.node, activity, exchange)
    relay = configure_operator_relay(
        config,
        writes,
        local_agents,
        apply,
        activity,
        exchange=exchange,
        now=now,
        remote_children=None if workers is None else workers.query,
        external_rows=external_rows,
        directory=directory,
        agent_rows=agent_rows,
        unlisted_parents=archived | inactive_parent_links(config.agents, activity.aliases),
    )
    return workers, relay


class UserSendObserver(Protocol):
    def __call__(self, agent: UUID, *, operation_key: str | None = None) -> None: ...


_RELAY_LOG = logging.getLogger(__name__)


def _agents_failed(reason: str) -> JSONAnswer:
    """A peer's agent listing failed: logged here, and its reason returned to the asking host."""
    _RELAY_LOG.error("Operator peer agent listing failed: %s", reason)
    return 500, canonical_json({"error": reason[:2048]}), _JSON_CONTENT


def notify_inserted_user_send(
    observer: UserSendObserver | None, agent: UUID, answer: tuple[int, bytes, str]
) -> None:
    if observer is None or answer[0] != 200:
        return
    try:
        payload = object_of(json.loads, answer[1])
    except ValueError:
        _RELAY_LOG.debug("Skipping non-JSON operator send response")
        return
    if is_object_dict(payload) and payload.get("inserted") is True:
        op_id = payload.get("inbox_operation_id")
        observer(agent, operation_key=op_id if isinstance(op_id, str) else None)


def wrap_scoped_send_observer(
    base: RouteHandler, observer: UserSendObserver | None
) -> RouteHandler:
    if observer is None:
        return base

    async def handle(raw: bytes) -> tuple[int, bytes, str]:
        answer = await base(raw)
        if answer[0] != 200:
            return answer
        try:
            req = object_of(json.loads, raw)
        except ValueError:
            _RELAY_LOG.debug("Skipping non-JSON scoped operator request")
            return answer
        if (
            is_object_dict(req)
            and req.get("action") == "send"
            and isinstance(raw_agent := req.get("agent"), str)
        ):
            try:
                agent = parse_agent_uuid(UUID(raw_agent))
            except ValueError:
                _RELAY_LOG.debug("Skipping scoped send with invalid agent UUID")
                return answer
            notify_inserted_user_send(observer, agent, answer)
        return answer

    return handle


def _action_request_limit(action: OperatorAction) -> int:
    return RESTART_REQUEST_LIMIT if action == "configure" else MAX_OPERATOR_REQUEST
