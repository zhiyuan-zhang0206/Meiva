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
from base.api_contracts.notification import NotificationSnapshot
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import PeerContractError, canonical_json
from base.daemon.health import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import (
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerNotHomeReply,
)
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostRoute,
    HostScopeCheck,
    RosterCache,
)

from ..config import HostConfig
from ..registry_store import read_archived_parents
from .directory import PeerDirectory
from .listener import PeerRoute
from .user_activity import UserActivity, WorkerIdentity, inactive_parent_links
from .user_roster import (
    AgentRoute,
    ReadRemoteWorkerObservations,
    ReadWorkerObservations,
    UserWorkersPeer,
    build_user_workers,
    collect_roster,
    lineage_end,
    lineage_links,
    roster_parent_links,
    visible_roster,
)
from .user_wire import (
    MAX_USER_REPLY,
    MAX_USER_REQUEST,
    USER_AGENTS_PATH,
    USER_DIRECTORY_PATH,
    USER_LINEAGE_PATH,
    USER_NOTIFICATIONS_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    LiveOperations,
    LiveUserAgent,
    PeerAgentsReply,
    PeerDirectoryReply,
    PeerDirectoryRequest,
    PeerHostedAgent,
    PeerLineageReply,
    PeerLineageRequest,
    PeerNotificationsReply,
    PeerNotificationsRequest,
    PeerRosterReply,
    PeerUserRequest,
    RosterFocus,
    ScopedUserCall,
    UserAction,
    UserReply,
    WorkerObservation,
    live_operations,
)

type JSONAnswer = tuple[int, bytes, str]
type ReadAgentRows = Callable[[], Awaitable[tuple[RosterAgent, ...]]]
type ApplyUser = Callable[[UserAction, UUID, bytes, HostScopeCheck], Awaitable[JSONAnswer]]
type LocalNotificationSnapshot = Callable[[], Awaitable[NotificationSnapshot]]


class ReadActivity(Protocol):
    async def __call__(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: HostScopeCheck,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveUserAgent | None: ...


_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_CONTENT = "application/json"
_EXCHANGE_TIMEOUT = 5.0
_LINEAGE_BATCH = 1_024


def _error_answer(status: int, message: str) -> JSONAnswer:
    return (
        status,
        PeerErrorReply(error=message).model_dump_json().encode("utf-8"),
        _JSON_CONTENT,
    )


def _unavailable() -> JSONAnswer:
    return _error_answer(503, "user peer unavailable; operation outcome may be unconfirmed")


def _not_found() -> JSONAnswer:
    return _error_answer(404, "agent is not hosted on any cluster node")


def _peer_refused() -> JSONAnswer:
    return _error_answer(403, "user peer refused")


def _placement_changed() -> JSONAnswer:
    return _error_answer(409, "user placement has changed")


class UserReplyVerificationError(PeerContractError):
    pass


@dataclass(frozen=True, slots=True)
class PeerNotificationRead:
    """The configured peers' last snapshots in node order, plus the nodes that just failed."""

    snapshots: tuple[NotificationSnapshot, ...]
    failed: frozenset[str]


@dataclass(slots=True)
class NotificationPeerCache:
    """Each peer's last successful notification snapshot, retained across transient failures."""

    snapshots: dict[str, NotificationSnapshot] = field(
        default_factory=dict[str, NotificationSnapshot]
    )
    failed: set[str] = field(default_factory=set[str])

    def prune(self, known: frozenset[str]) -> None:
        for node in tuple(self.snapshots):
            if node not in known:
                del self.snapshots[node]
        self.failed.intersection_update(known)

    def record(self, node: str, snapshot: NotificationSnapshot | None) -> None:
        if snapshot is None:
            self.failed.add(node)
            return
        self.snapshots[node] = snapshot
        self.failed.discard(node)

    def ordered(self, known: frozenset[str]) -> tuple[NotificationSnapshot, ...]:
        return tuple(self.snapshots[node] for node in sorted(known) if node in self.snapshots)


# meiva:note
# The authorization of a user action applied on `local` (the local node itself for a local
# caller): `local` still hosts the Agent writably in its registry.
def local_host_scope(local: str) -> HostScopeCheck:
    def authorize(state: AuthorityState) -> None:
        if not state.writable or state.host_node != local:
            raise NotCurrentHostError("user placement changed during authorization")

    return authorize


@dataclass(frozen=True, slots=True)
class UserRelay:
    """Serves the frontend's user calls for Agents hosted on any cluster node.

    A peer is trusted when its request carries the cluster token (checked by the peer listener) and
    names another known cluster host; no per-Agent authorization exists.
    """

    writes: HostLocalWrites
    apply: ApplyUser
    local_agents: Callable[[], Sequence[UUID]]
    exchange: AgentMessagePeerExchange | None
    now: Callable[[], datetime]
    activity: ReadActivity
    local_children: ReadWorkerObservations
    roster_deadline: float = 3.5
    remote_children: ReadRemoteWorkerObservations | None = None
    peer_nodes: frozenset[str] = frozenset()
    directory: PeerDirectory | None = None
    workers: Mapping[UUID, WorkerIdentity] = field(default_factory=dict[UUID, WorkerIdentity])
    agent_rows: ReadAgentRows | None = None
    unlisted_parents: Mapping[UUID, UUID] = field(default_factory=dict[UUID, UUID])
    local_notifications: LocalNotificationSnapshot | None = None
    notification_deadline: float = 1.0
    notification_cache: NotificationPeerCache = field(default_factory=NotificationPeerCache)
    _this_host: str = field(init=False, repr=False)
    placements: RosterCache[HostRoute] = field(default_factory=RosterCache[HostRoute], init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_this_host", self.writes.node.local_node)
        if self.directory is None and self.exchange is not None:
            directory = PeerDirectory(self.exchange, self._this_host, self.peer_nodes)
            object.__setattr__(self, "directory", directory)

    def _remote_hosts(self) -> frozenset[str]:
        return self.peer_nodes - {self._this_host}

    def _is_known_host(self, node: str) -> bool:
        return self.writes.is_known_host(node)

    def _local_scope(self) -> HostScopeCheck:
        return local_host_scope(self._this_host)

    def _hosted_here(self, agent: UUID) -> bool:
        return agent in self.local_agents()

    async def _remote(
        self, route: AgentRoute, action: UserAction, values: dict[str, JsonValue]
    ) -> UserReply:
        return await self._remote_exchange(route, action, values)

    async def _post(
        self, node: str, path: str, body: bytes, *, request_limit: int = MAX_USER_REQUEST
    ) -> bytes:
        if self.exchange is None:
            raise ConnectionError("user relay has no enrolled peer exchange")
        if len(body) > request_limit:
            raise ValueError("user relay request exceeds its limit")
        async with asyncio.timeout(_EXCHANGE_TIMEOUT):
            return await self.exchange.post_peer(node, path, body, limit=MAX_USER_REPLY)

    async def _remote_exchange(
        self, route: AgentRoute, action: UserAction, values: dict[str, JsonValue]
    ) -> UserReply:
        outgoing = PeerUserRequest(
            ingress=self._this_host,
            agent=route.agent,
            action=action,
            values=values,
        ).wire()
        reply = await self._post(
            route.audience,
            USER_PEER_PATH,
            outgoing,
            request_limit=_action_request_limit(action),
        )
        try:
            return UserReply.model_validate_json(reply)
        except ValueError as error:
            raise UserReplyVerificationError("user reply could not be verified") from error

    async def scoped(self, raw: bytes) -> JSONAnswer:
        try:
            call = ScopedUserCall.model_validate_json(raw)
            if call.values.get("agent") != str(call.agent):
                return _error_answer(400, "user request targets a different Agent")
        except ValueError:
            return _error_answer(400, "invalid user request")
        raw_values = canonical_json(dict[str, object](call.values))
        answer = await self.forward(call.action, call.agent, raw_values)
        if answer is not None:
            return answer
        if not self._hosted_here(call.agent):
            return _not_found()
        return await self._apply_here(call.action, call.agent, raw_values)

    async def _apply_here(self, action: UserAction, agent: UUID, raw: bytes) -> JSONAnswer:
        local = self._this_host
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements((agent,)))
        )
        if not any(p.host_node == local for p in placements):
            return _placement_changed()
        try:
            return await self.apply(action, agent, raw, self._local_scope())
        except NotCurrentHostError:
            return _placement_changed()

    async def forward(
        self,
        action: UserAction,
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
            return _unavailable()
        except PeerHTTPStatusError as exc:
            return _peer_refusal(exc, action)
        except UserReplyVerificationError:
            return _peer_refused() if action == "workspace_files" else _unavailable()
        except (OSError, SQLiteError, ValueError):
            return _unavailable()

    async def _forward_remote(
        self,
        action: UserAction,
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
            return _unavailable() if unreachable else None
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
            return _error_answer(400, "user live roster takes only a focus")
        try:
            routes = self._listed(await self._local_routes(), focus)
            remote, failed = await self._peer_rosters(focus)
            current, local_children, incomplete = await collect_roster(
                self._this_host,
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
            return _unavailable()
        parents = await self._roster_parents(current, local_children)
        agents = visible_roster(current, local_children, focus=focus, parent_links=parents)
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
        current: dict[UUID, LiveUserAgent],
        observations: tuple[WorkerObservation, ...],
    ) -> dict[UUID, UUID]:
        parents = self._local_parent_links() | roster_parent_links(current, observations)
        peers = self._remote_hosts()
        if self.exchange is None or not peers:
            return parents
        present = set(current)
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
                    request = PeerLineageRequest(ingress=self._this_host, agents=batch).wire()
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
            raw = await self._post(node, USER_LINEAGE_PATH, request)
            reply = PeerLineageReply.model_validate_json(raw)
        except (OSError, ValueError):
            # An unreachable or refusing peer adds no lineage; its roster rows still supply direct edges.
            return {}
        return lineage_links(missing, reply.parents)

    async def receive_lineage(self, raw: bytes) -> JSONAnswer:
        if len(raw) > MAX_USER_REQUEST:
            return _peer_refused()
        try:
            request = PeerLineageRequest.model_validate_json(raw)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _peer_refused()
        if request.ingress == self._this_host or not self._is_known_host(request.ingress):
            return _peer_refused()
        links = lineage_links(request.agents, self._local_parent_links())
        body = PeerLineageReply(parents=links).wire()
        return (200, body, _JSON_CONTENT) if len(body) <= MAX_USER_REPLY else _unavailable()

    async def receive_notifications(self, raw: bytes) -> JSONAnswer:
        if len(raw) > MAX_USER_REQUEST:
            return _peer_refused()
        try:
            request = PeerNotificationsRequest.model_validate_json(raw)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _peer_refused()
        if not self._trusted_ingress(request.ingress):
            return _peer_refused()
        local = self.local_notifications
        if local is None:
            return _unavailable()
        try:
            snapshot = await local()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        reply = PeerNotificationsReply(
            node=self._this_host,
            notifications=snapshot.notifications,
        ).wire()
        if len(reply) > MAX_USER_REPLY:
            return _unavailable()
        return 200, reply, _JSON_CONTENT

    async def peer_notifications(self) -> PeerNotificationRead:
        """Read every configured peer's local snapshot, keeping each node's last success.

        Peers are polled in parallel under `notification_deadline`; a failed, malformed or
        unreachable peer keeps its previous snapshot and is reported in `failed`. Nodes no
        longer in the configured peer set are pruned before the read.
        """
        remote = self._remote_hosts()
        cache = self.notification_cache
        cache.prune(remote)
        if self.exchange is None or not remote:
            return PeerNotificationRead(
                snapshots=cache.ordered(remote),
                failed=frozenset(cache.failed),
            )
        request = PeerNotificationsRequest(ingress=self._this_host).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(self.notification_deadline):
                    raw = await self._post(node, USER_NOTIFICATIONS_PATH, request)
                reply = PeerNotificationsReply.model_validate_json(raw)
                snapshot = NotificationSnapshot(notifications=reply.notifications)
            except (
                NotCurrentHostError,
                OSError,
                SQLiteError,
                ValueError,
                TimeoutError,
            ) as error:
                _RELAY_LOG.warning(
                    "Peer %s notification snapshot failed: %s",
                    node,
                    type(error).__name__,
                )
                cache.record(node, None)
                return
            if reply.node != node:
                _RELAY_LOG.warning(
                    "Peer %s notification snapshot named %s",
                    node,
                    reply.node,
                )
                cache.record(node, None)
                return
            cache.record(node, snapshot)

        async with asyncio.TaskGroup() as tasks:
            for node in sorted(remote):
                _ = tasks.create_task(ask(node))
        return PeerNotificationRead(
            snapshots=cache.ordered(remote),
            failed=frozenset(cache.failed),
        )

    def routes(self) -> tuple[PeerRoute, ...]:
        """Every user relay route served on the private peer listener."""
        return (
            PeerRoute(USER_PEER_PATH, self.receive, RESTART_REQUEST_LIMIT),
            PeerRoute(USER_DIRECTORY_PATH, self.receive_directory, MAX_USER_REQUEST),
            PeerRoute(USER_ROSTER_PATH, self.receive_roster, MAX_USER_REQUEST),
            PeerRoute(USER_LINEAGE_PATH, self.receive_lineage, MAX_USER_REQUEST),
            PeerRoute(USER_AGENTS_PATH, self.receive_agents, MAX_USER_REQUEST),
            PeerRoute(USER_NOTIFICATIONS_PATH, self.receive_notifications, MAX_USER_REQUEST),
        )

    async def warm(self) -> None:
        """Read every local placement once, so the first roster after a start is cheap too."""
        _ = await self._local_routes()

    async def _local_routes(self) -> list[AgentRoute]:
        local = self._this_host
        agents = tuple(self.local_agents())
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements(agents, self.placements))
        )
        return [AgentRoute(p.agent, local) for p in placements if p.host_node == local]

    # meiva:note
    # The roster's own rows: every local Agent except hidden workers, which reach the roster as
    # their parent's worker observations instead. A host carries thousands of finished hidden
    # workers; reading each one's activity row overran the roster deadline, so the local node
    # reported itself incomplete in its own answer. The user's focus is listed even if hidden.
    def _listed(self, routes: list[AgentRoute], focus: RosterFocus | None) -> list[AgentRoute]:
        def listed(agent: UUID) -> bool:
            identity = self.workers.get(agent)
            if identity is None or identity.display_to_user:
                return True
            return focus is not None and focus.matches(agent, identity.alias)

        return [route for route in routes if listed(route.agent)]

    async def _peer_rosters(
        self, focus: RosterFocus | None
    ) -> tuple[dict[str, tuple[LiveUserAgent, ...]], set[str]]:
        rosters: dict[str, tuple[LiveUserAgent, ...]] = {}
        failed: set[str] = set()
        request = PeerDirectoryRequest(ingress=self._this_host, focus=focus).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(self.roster_deadline):
                    raw = await self._post(node, USER_ROSTER_PATH, request)
                reply = PeerRosterReply[object].model_validate_json(raw)
            except (OSError, ValueError, TimeoutError):
                failed.add(node)
                return
            if reply.node != node:
                failed.add(node)
                return
            rows: list[LiveUserAgent] = []
            for index, raw_row in enumerate(reply.agents, start=1):
                try:
                    row = LiveUserAgent.model_validate_json(json.dumps(raw_row))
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
        """Every peer's own user roster rows, each peer bounded by the roster deadline."""
        rows: dict[str, tuple[RosterAgent, ...]] = {}
        failed: set[str] = set()
        request = PeerDirectoryRequest(ingress=self._this_host).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(self.roster_deadline):
                    raw = await self._post(node, USER_AGENTS_PATH, request)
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
            return _peer_refused()
        try:
            rows = await self.agent_rows()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
            return _agents_failed(f"agent rows unavailable: {error}")
        reply = PeerAgentsReply[RosterAgent](node=self._this_host, agents=rows).wire()
        if len(reply) > MAX_USER_REPLY:
            return _agents_failed(f"{len(rows)} agent rows exceed the reply limit")
        return 200, reply, _JSON_CONTENT

    async def _activity(self, route: AgentRoute) -> LiveUserAgent | None:
        try:
            return await self.activity(
                route.agent,
                live_operations(),
                self._local_scope(),
                include_schedules=True,
                include_workers=True,
            )
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    def _trusted_ingress(self, ingress: str) -> bool:
        return ingress != self._this_host and self._is_known_host(ingress)

    async def _member(self, raw: bytes) -> PeerDirectoryRequest | None:
        """The calling peer's directory request, when it names another known cluster host."""
        try:
            if len(raw) > MAX_USER_REQUEST:
                return None
            request = PeerDirectoryRequest.model_validate_json(raw)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return None
        return request if self._trusted_ingress(request.ingress) else None

    async def receive_directory(self, raw: bytes) -> JSONAnswer:
        if await self._member(raw) is None:
            return _peer_refused()
        try:
            routes = await self._local_routes()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        reply = PeerDirectoryReply(
            node=self._this_host,
            agents=tuple(PeerHostedAgent(agent=r.agent) for r in routes),
        )
        return 200, reply.wire(), _JSON_CONTENT

    async def receive_roster(self, raw: bytes) -> JSONAnswer:
        request = await self._member(raw)
        if request is None:
            return _peer_refused()
        try:
            routes = self._listed(await self._local_routes(), request.focus)
            rows = await asyncio.gather(*(self._peer_row(route) for route in routes))
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        reply = PeerRosterReply[LiveUserAgent](
            node=self._this_host, agents=tuple(row for row in rows if row is not None)
        ).wire()
        if len(reply) > MAX_USER_REPLY:
            return _unavailable()
        return 200, reply, _JSON_CONTENT

    async def _peer_row(self, route: AgentRoute) -> LiveUserAgent | None:
        try:
            return await self.activity(
                route.agent,
                live_operations(),
                self._local_scope(),
                include_schedules=True,
                include_workers=True,
            )
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    async def receive(self, raw: bytes) -> JSONAnswer:
        local = self._this_host
        try:
            call = PeerUserRequest.model_validate_json(raw)
            if len(raw) > _action_request_limit(call.action):
                return _error_answer(413, "user relay request exceeds its limit")
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _peer_refused()
        if call.ingress == local or not self._is_known_host(call.ingress):
            return _peer_refused()
        try:
            target = await asyncio.to_thread(self.writes.read_route_snapshot, call.agent)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _not_home(None)
        if target.host_node != local:
            return _not_home(target.host_node)
        status, body, _ = await self.apply(
            call.action,
            call.agent,
            canonical_json(dict[str, object](call.values)),
            self._local_scope(),
        )
        try:
            values = _JSON_OBJECT.validate_json(body)
            response = UserReply.model_validate({"status": status, "values": values}).wire()
        except ValueError:
            return _unavailable()
        if len(response) > MAX_USER_REPLY:
            return _unavailable()
        return 200, response, _JSON_CONTENT


# meiva:note
# The peer's answer says the directory's route was stale and nothing was applied: the peer is not
# the Agent's host (`not_home`). It refuses before it applies the action, so the relay refreshes the
# directory and asks once more.
def _stale_route(answer: UserReply) -> bool:
    if answer.status != 404:
        return False
    try:
        _ = PeerNotHomeReply.model_validate(answer.values)
    except ValidationError:
        return False
    return True


def _not_home(host_name: str | None) -> JSONAnswer:
    values = PeerNotHomeReply(host_node=host_name).model_dump(mode="json")
    return 200, UserReply(status=404, values=values).wire(), _JSON_CONTENT


def _peer_refusal(exc: PeerHTTPStatusError, action: UserAction) -> JSONAnswer:
    if exc.body:
        try:
            values = _JSON_OBJECT.validate_json(exc.body)
        except ValueError:
            return _unavailable()
        return exc.status, canonical_json(dict[str, object](values)), _JSON_CONTENT
    return _peer_refused() if action == "workspace_files" else _unavailable()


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
            raise ValueError("user live roster takes only a focus")


def configure_user_relay(
    config: HostConfig,
    writes: HostLocalWrites,
    local_agents: Callable[[], Sequence[UUID]],
    apply: ApplyUser,
    activity: UserActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    remote_children: ReadRemoteWorkerObservations | None = None,
    directory: PeerDirectory | None = None,
    agent_rows: ReadAgentRows | None = None,
    unlisted_parents: Mapping[UUID, UUID] | None = None,
    local_notifications: LocalNotificationSnapshot | None = None,
) -> UserRelay:
    peer_nodes: frozenset[str] = (
        frozenset(config.peer.endpoints) if config.peer is not None else frozenset()
    )
    return UserRelay(
        writes,
        apply,
        local_agents,
        exchange,
        now,
        activity.read,
        activity.children,
        remote_children=remote_children,
        peer_nodes=peer_nodes,
        directory=directory,
        workers=activity.workers,
        agent_rows=agent_rows,
        unlisted_parents=unlisted_parents or {},
        local_notifications=local_notifications,
    )


async def configure_user_peers(
    config: HostConfig,
    writes: HostLocalWrites,
    local_agents: Callable[[], Sequence[UUID]],
    apply: ApplyUser,
    activity: UserActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    directory: PeerDirectory | None = None,
    agent_rows: ReadAgentRows | None = None,
    local_notifications: LocalNotificationSnapshot | None = None,
) -> tuple[UserWorkersPeer | None, UserRelay]:
    archived = await asyncio.to_thread(
        read_archived_parents, writes.node.host_db, timeout_s=writes.node.timeout_s
    )
    workers = build_user_workers(config.node, activity, exchange)
    relay = configure_user_relay(
        config,
        writes,
        local_agents,
        apply,
        activity,
        exchange=exchange,
        now=now,
        remote_children=None if workers is None else workers.query,
        directory=directory,
        agent_rows=agent_rows,
        unlisted_parents=archived | inactive_parent_links(config.agents, activity.aliases),
        local_notifications=local_notifications,
    )
    return workers, relay


class UserSendObserver(Protocol):
    def __call__(self, agent: UUID, *, operation_key: str | None = None) -> None: ...


_RELAY_LOG = logging.getLogger(__name__)


def _agents_failed(reason: str) -> JSONAnswer:
    """A peer's agent listing failed: logged here, and its reason returned to the asking host."""
    _RELAY_LOG.error("User peer agent listing failed: %s", reason)
    return _error_answer(500, reason[:2048])


def notify_inserted_user_send(
    observer: UserSendObserver | None, agent: UUID, answer: tuple[int, bytes, str]
) -> None:
    if observer is None or answer[0] != 200:
        return
    try:
        payload = object_of(json.loads, answer[1])
    except ValueError:
        _RELAY_LOG.debug("Skipping non-JSON user send response")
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
            _RELAY_LOG.debug("Skipping non-JSON scoped user request")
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


def _action_request_limit(action: UserAction) -> int:
    return RESTART_REQUEST_LIMIT if action == "configure" else MAX_USER_REQUEST
