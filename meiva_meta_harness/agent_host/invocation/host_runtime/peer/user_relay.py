import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter, ValidationError

from base.api_contracts.conversation.live_chat import AgentRosterPage
from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.host_capability_wire import RESTART_REQUEST_LIMIT
from base.api_contracts.identity import parse_agent_uuid
from meiva_meta_harness.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostRoute,
    HostScopeCheck,
    RosterCache,
)
from meiva_meta_harness.browser_http.contracts.session import (
    REQUEST_VERIFICATION_FAILED,
    BrowserError,
)
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.cluster.authority.peer_contract.authority import AuthorityState
from meiva_meta_harness.cluster.authority.peer_contract.trust import (
    PeerContractError,
    canonical_json,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.host.net.peer_exchange import (
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerNotHomeReply,
)

from ...peer_pull import PULL_TIMEOUT_S, pull
from ..config import HostConfig
from ..registry_store import read_archived_parents
from .directory import PeerDirectory
from .listener import PeerRoute
from .user_activity import UserActivity, WorkerIdentity, inactive_parent_links
from .user_roster import (
    AgentRoute,
    ReadWorkerObservations,
    roster_parent_links,
    visible_roster,
)
from .user_wire import (
    MAX_USER_REPLY,
    MAX_USER_REQUEST,
    USER_DIRECTORY_PATH,
    USER_NOTIFICATIONS_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    LiveOperations,
    LiveUserAgent,
    PeerDirectoryReply,
    PeerDirectoryRequest,
    PeerNotificationsReply,
    PeerNotificationsRequest,
    PeerRosterReply,
    PeerUserRequest,
    RosterFocus,
    ScopedUserCall,
    UserAction,
    UserReply,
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
    reply = BrowserError(code=REQUEST_VERIFICATION_FAILED, error="user peer refused")
    return 403, reply.model_dump_json(exclude_none=True).encode(), _JSON_CONTENT


def _placement_changed() -> JSONAnswer:
    return _error_answer(409, "user placement has changed")


class UserReplyVerificationError(PeerContractError):
    pass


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
    peer_nodes: frozenset[str] = frozenset()
    directory: PeerDirectory | None = None
    workers: Mapping[UUID, WorkerIdentity] = field(default_factory=dict[UUID, WorkerIdentity])
    agent_rows: ReadAgentRows | None = None
    unlisted_parents: Mapping[UUID, UUID] = field(default_factory=dict[UUID, UUID])
    local_notifications: LocalNotificationSnapshot | None = None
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
        if self._hosted_here(agent):
            return None
        if self.exchange is None:
            return _unavailable() if self._remote_hosts() else None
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
    ) -> JSONAnswer | None:
        if self.directory is None:
            return None
        home = await self.directory.locate(agent)
        if home is None:
            return None
        values = _JSON_OBJECT.validate_json(raw)
        answer = await self._remote(AgentRoute(agent, home.node), action, values)
        if _stale_route(answer):
            if self._hosted_here(agent):
                return await self._apply_here(action, agent, raw)
            current = await self.directory.locate(agent)
            if current is None:
                return _not_found()
            answer = await self._remote(AgentRoute(agent, current.node), action, values)
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    async def live_roster(self, raw: bytes) -> JSONAnswer:
        try:
            focus = _roster_focus(raw)
        except ValueError:
            return _error_answer(400, "user live roster takes only a focus")
        request = PeerDirectoryRequest(ingress=self._this_host, focus=focus).wire()
        try:
            local, remote = await asyncio.gather(
                self._local_roster(focus),
                pull(
                    self.exchange,
                    self._remote_hosts(),
                    USER_ROSTER_PATH,
                    request,
                    PeerRosterReply.model_validate_json,
                    limit=MAX_USER_REPLY,
                ),
            )
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        snapshots = (local, *remote.replies.values())
        current: dict[UUID, LiveUserAgent] = {}
        conflicts: set[UUID] = set()
        parents: dict[UUID, UUID] = {}
        for snapshot in snapshots:
            parents.update(snapshot.parents)
            for row in snapshot.agents:
                if row.agent in current:
                    conflicts.add(row.agent)
                current[row.agent] = row
        for agent in conflicts:
            del current[agent]
        workers = tuple(
            item
            for snapshot in snapshots
            for item in snapshot.workers
            if item.worker.agent not in conflicts
        )
        agents = visible_roster(
            dict(sorted(current.items())), workers, focus=focus, parent_links=parents
        )
        roster = AgentRosterPage[dict[str, object]](
            agents=tuple(agents),
            unavailable_hosts=remote.unavailable_hosts,
        )
        return 200, canonical_json(roster.model_dump(mode="json")), _JSON_CONTENT

    def _local_parent_links(self) -> dict[UUID, UUID]:
        return dict(self.unlisted_parents) | {
            agent: identity.parent for agent, identity in tuple(self.workers.items())
        }

    async def _local_roster(self, focus: RosterFocus | None) -> PeerRosterReply:
        slots = asyncio.Semaphore(8)

        async def row(route: AgentRoute) -> LiveUserAgent | None:
            async with slots:
                return await self.activity(
                    route.agent,
                    live_operations(),
                    self._local_scope(),
                    include_schedules=True,
                    include_workers=True,
                )

        async with asyncio.timeout(PULL_TIMEOUT_S):
            routes = self._listed(await self._local_routes(), focus)
            results = await asyncio.gather(*(row(route) for route in routes))
            agents = tuple(item for item in results if item is not None)
            parents = self._local_parent_links()
            roots = tuple(
                sorted(set(parents.values()) - parents.keys() - {a.agent for a in agents})
            )
            workers = await self.local_children(*roots) if roots else ()
        return PeerRosterReply(
            node=self._this_host,
            agents=agents,
            workers=workers,
            parents=parents | roster_parent_links({a.agent: a for a in agents}, workers),
        )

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

    async def peer_notifications(self) -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        remote = await pull(
            self.exchange,
            self._remote_hosts(),
            USER_NOTIFICATIONS_PATH,
            PeerNotificationsRequest(ingress=self._this_host).wire(),
            PeerNotificationsReply.model_validate_json,
            limit=MAX_USER_REPLY,
        )
        return (
            tuple(
                NotificationSnapshot(notifications=reply.notifications, unavailable_hosts=())
                for reply in remote.replies.values()
            ),
            remote.unavailable_hosts,
        )

    def routes(self) -> tuple[PeerRoute, ...]:
        return (
            PeerRoute(USER_PEER_PATH, self.receive, RESTART_REQUEST_LIMIT),
            PeerRoute(USER_DIRECTORY_PATH, self.receive_directory, MAX_USER_REQUEST),
            PeerRoute(USER_ROSTER_PATH, self.receive_roster, MAX_USER_REQUEST),
            PeerRoute(USER_NOTIFICATIONS_PATH, self.receive_notifications, MAX_USER_REQUEST),
        )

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

    async def peer_agent_rows(self) -> tuple[dict[str, tuple[RosterAgent, ...]], set[str]]:
        if self.directory is None:
            return {}, set(self._remote_hosts())
        snapshot = await self.directory.snapshot()
        return (
            {node: reply.agents for node, reply in snapshot.replies.items()},
            set(snapshot.unavailable_hosts),
        )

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
        if await self._member(raw) is None or self.agent_rows is None:
            return _peer_refused()
        try:
            async with asyncio.timeout(PULL_TIMEOUT_S):
                rows = await self.agent_rows()
            reply = PeerDirectoryReply(node=self._this_host, agents=rows).wire()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        return (200, reply, _JSON_CONTENT) if len(reply) <= MAX_USER_REPLY else _unavailable()

    async def receive_roster(self, raw: bytes) -> JSONAnswer:
        request = await self._member(raw)
        if request is None:
            return _peer_refused()
        try:
            reply = (await self._local_roster(request.focus)).wire()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        return (200, reply, _JSON_CONTENT) if len(reply) <= MAX_USER_REPLY else _unavailable()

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
    values = PeerNotHomeReply.for_host(host_name).model_dump(mode="json")
    return 200, UserReply(status=404, values=values).wire(), _JSON_CONTENT


def _peer_refusal(exc: PeerHTTPStatusError, action: UserAction) -> JSONAnswer:
    if exc.status == 403:
        return _peer_refused()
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
) -> UserRelay:
    archived = await asyncio.to_thread(
        read_archived_parents, writes.node.host_db, timeout_s=writes.node.timeout_s
    )
    return configure_user_relay(
        config,
        writes,
        local_agents,
        apply,
        activity,
        exchange=exchange,
        now=now,
        directory=directory,
        agent_rows=agent_rows,
        unlisted_parents=archived | inactive_parent_links(config.agents, activity.aliases),
        local_notifications=local_notifications,
    )


def _action_request_limit(action: UserAction) -> int:
    return RESTART_REQUEST_LIMIT if action == "configure" else MAX_USER_REQUEST
