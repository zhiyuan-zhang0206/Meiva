import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import JsonValue, TypeAdapter, ValidationError

from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.host_capability_wire import RESTART_REQUEST_LIMIT
from base.clock import utc_now
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
    parse_scoped_user,
    roster_answer,
    roster_focus,
    user_values,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    DirectoryUnavailableError,
    HostDirectorySnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.scope import (
    JSONAnswer,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    AgentRoute,
    ClusterLiveness,
)
from meiva_meta_harness.browser_http.contracts.session import (
    REQUEST_VERIFICATION_FAILED,
    BrowserError,
)
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.trust import (
    PeerContractError,
    canonical_json,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.pull import PULL_TIMEOUT_S, pull
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_wire import (
    MAX_USER_REPLY,
    MAX_USER_REQUEST,
    USER_DIRECTORY_PATH,
    USER_NOTIFICATIONS_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    USER_SUBTREE_PATH,
    PeerDirectoryRequest,
    PeerNotificationsReply,
    PeerNotificationsRequest,
    PeerSubtreeRequest,
    PeerUserRequest,
    UserReply,
)
from meiva_meta_harness.host.net.peer_exchange import (
    CATALOGUE_CHECK_TIMEOUT_S,
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerNotHomeReply,
    PeerTimeoutError,
    PeerUnreachableError,
)

_log = logging.getLogger(__name__)
_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_CONTENT = "application/json"
_EXCHANGE_TIMEOUT = 5.0
# A file reply carries up to 4 MiB, so it is given no total deadline: a slow link is not a lost Host.
# It fails when no byte arrives for this long.
_FILE_IDLE_TIMEOUT = 30.0
_FILE_ACTIONS = frozenset({"workspace_files", "attachment"})


def _error_answer(status: int, message: str) -> JSONAnswer:
    return (
        status,
        PeerErrorReply(error=message).model_dump_json().encode("utf-8"),
        _JSON_CONTENT,
    )


def _unavailable() -> JSONAnswer:
    return _error_answer(503, "user peer unavailable; operation outcome may be unconfirmed")


def file_peer_failure(error: Exception) -> JSONAnswer:
    """Why a file could not be read from the Host that has it."""
    if isinstance(error, (PeerUnreachableError, DirectoryUnavailableError)):
        status, code = 503, "file_host_unreachable"
    elif isinstance(error, (TimeoutError, PeerTimeoutError)):
        status, code = 504, "file_host_timeout"
    else:
        status, code = 502, "file_host_failed"
    _log.warning("File read from a peer failed: %s: %s", type(error).__name__, error)
    reply = BrowserError(code=code)
    return status, reply.model_dump_json(exclude_none=True).encode(), _JSON_CONTENT


def _file_agent_missing() -> JSONAnswer:
    reply = BrowserError(code="agent_not_found")
    return 404, reply.model_dump_json(exclude_none=True).encode(), _JSON_CONTENT


def _not_found() -> JSONAnswer:
    return _error_answer(404, "agent is not hosted on any cluster node")


def _peer_refused() -> JSONAnswer:
    reply = BrowserError(code=REQUEST_VERIFICATION_FAILED, error="user peer refused")
    return 403, reply.model_dump_json(exclude_none=True).encode(), _JSON_CONTENT


def _placement_changed() -> JSONAnswer:
    return _error_answer(409, "user placement has changed")


class UserReplyVerificationError(PeerContractError):
    pass


@dataclass(frozen=True, slots=True)
class UserRelay:
    """Serves the frontend's user calls for Agents hosted on any cluster node.

    A peer is trusted when its request carries the cluster token (checked by the peer listener) and
    names another known cluster host; no per-Agent authorization exists.
    """

    local: HostLocalAPI
    exchange: AgentMessagePeerExchange | None
    peer_nodes: frozenset[str] = frozenset()
    directory: PeerDirectory | None = None
    now: Callable[[], datetime] = utc_now
    # A silent peer says nothing about its Agents, so a page opened meanwhile still lists them.
    last_rosters: dict[str, LocalRosterSnapshot] = field(
        default_factory=dict[str, LocalRosterSnapshot], init=False
    )

    @property
    def _this_host(self) -> str:
        return self.local.node

    def __post_init__(self) -> None:
        if self.directory is None and self.exchange is not None:
            directory = PeerDirectory(self.exchange, self._this_host, self.peer_nodes)
            object.__setattr__(self, "directory", directory)

    def _remote_hosts(self) -> frozenset[str]:
        return self.peer_nodes - {self._this_host}

    def _is_known_host(self, node: str) -> bool:
        return self.local.writes.is_known_host(node)

    async def _remote(
        self, route: AgentRoute, action: UserAction, values: dict[str, JsonValue]
    ) -> UserReply:
        return await self._remote_exchange(route, action, values)

    async def _post(
        self,
        node: str,
        path: str,
        body: bytes,
        *,
        request_limit: int = MAX_USER_REQUEST,
        timeout_s: float = _EXCHANGE_TIMEOUT,
        total: bool = True,
    ) -> bytes:
        """`timeout_s` bounds the whole exchange, or with `total` false each wait for a byte."""
        if self.exchange is None:
            raise ConnectionError("user relay has no enrolled peer exchange")
        if len(body) > request_limit:
            raise ValueError("user relay request exceeds its limit")
        async with asyncio.timeout(timeout_s if total else None):
            return await self.exchange.post_peer(
                node, path, body, limit=MAX_USER_REPLY, timeout_s=timeout_s
            )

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
            timeout_s=_action_timeout_s(action),
            total=action not in _FILE_ACTIONS,
        )
        try:
            return UserReply.model_validate_json(reply)
        except ValueError as error:
            raise UserReplyVerificationError("user reply could not be verified") from error

    async def scoped(self, raw: bytes) -> JSONAnswer:
        call = parse_scoped_user(raw)
        if isinstance(call, tuple):
            return call
        raw_values = user_values(call)
        answer = await self.forward(call.action, call.agent, raw_values)
        if answer is not None:
            return answer
        if not self.local.hosted_here(call.agent):
            return _file_agent_missing() if call.action in _FILE_ACTIONS else _not_found()
        return await self.local.apply_here(call.action, call.agent, raw_values)

    async def forward(
        self,
        action: UserAction,
        agent: UUID,
        raw: bytes,
    ) -> JSONAnswer | None:
        """None when the Agent is hosted here (the local handler answers); else the peer's answer."""
        if self.local.hosted_here(agent):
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
        except (OSError, SQLiteError, ValueError) as error:
            return file_peer_failure(error) if action in _FILE_ACTIONS else _unavailable()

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
            if self.local.hosted_here(agent):
                return await self.local.apply_here(action, agent, raw)
            current = await self.directory.locate(agent)
            if current is None:
                return _not_found()
            answer = await self._remote(AgentRoute(agent, current.node), action, values)
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    async def live_roster(self, raw: bytes) -> JSONAnswer:
        try:
            focus = roster_focus(raw)
        except ValueError:
            return _error_answer(400, "user live roster takes only a focus")
        request = PeerDirectoryRequest(ingress=self._this_host, focus=focus).wire()
        try:
            local, remote = await asyncio.gather(
                self.local.local_roster(focus),
                pull(
                    self.exchange,
                    self._remote_hosts(),
                    USER_ROSTER_PATH,
                    request,
                    LocalRosterSnapshot.model_validate_json,
                    limit=MAX_USER_REPLY,
                ),
            )
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        replies = (local, *remote.replies.values())
        # An Agent that moved is listed by the Host that answers with it.
        answered = {row.agent for reply in replies for row in reply.agents}
        remembered = tuple(
            self.last_rosters[node].without(answered)
            for node in remote.unavailable_hosts
            if node in self.last_rosters
        )
        seen_at = self.now()
        self.last_rosters.update(
            (node, reply.last_known(seen_at)) for node, reply in remote.replies.items()
        )
        return roster_answer(focus, (*remembered, *replies), remote.unavailable_hosts)

    async def agent_liveness(self, agent: UUID) -> ClusterLiveness:
        return await self.local.agent_liveness(agent, self._peer_subtrees)

    async def _peer_subtrees(
        self, roots: tuple[UUID, ...], skip: frozenset[str], timeout: float
    ) -> tuple[tuple[LocalRosterSnapshot, ...], tuple[str, ...]]:
        remote = await pull(
            self.exchange,
            self._remote_hosts() - skip,
            USER_SUBTREE_PATH,
            PeerSubtreeRequest(ingress=self._this_host, roots=roots).wire(),
            LocalRosterSnapshot.model_validate_json,
            limit=MAX_USER_REPLY,
            timeout=timeout,
            # Every status read asks again, so a sleeping peer must not warn each time.
            log_level=logging.DEBUG,
        )
        return tuple(remote.replies.values()), remote.unavailable_hosts

    async def receive_subtree(self, raw: bytes) -> JSONAnswer:
        if len(raw) > MAX_USER_REQUEST:
            return _peer_refused()
        try:
            request = PeerSubtreeRequest.model_validate_json(raw)
        except ValueError:
            return _peer_refused()
        if not self._trusted_ingress(request.ingress):
            return _peer_refused()
        try:
            reply = (await self.local.local_subtree(request.roots)).wire()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        return (200, reply, _JSON_CONTENT) if len(reply) <= MAX_USER_REPLY else _unavailable()

    async def receive_notifications(self, raw: bytes) -> JSONAnswer:
        if len(raw) > MAX_USER_REQUEST:
            return _peer_refused()
        try:
            request = PeerNotificationsRequest.model_validate_json(raw)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _peer_refused()
        if not self._trusted_ingress(request.ingress):
            return _peer_refused()
        local = self.local.local_notifications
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
            PeerRoute(USER_SUBTREE_PATH, self.receive_subtree, MAX_USER_REQUEST),
        )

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
        if await self._member(raw) is None or self.local.agent_rows is None:
            return _peer_refused()
        try:
            async with asyncio.timeout(PULL_TIMEOUT_S):
                rows = await self.local.agent_rows()
            reply = HostDirectorySnapshot(node=self._this_host, agents=rows).wire()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _unavailable()
        return (200, reply, _JSON_CONTENT) if len(reply) <= MAX_USER_REPLY else _unavailable()

    async def receive_roster(self, raw: bytes) -> JSONAnswer:
        request = await self._member(raw)
        if request is None:
            return _peer_refused()
        try:
            reply = (await self.local.local_roster(request.focus)).wire()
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
            target = await asyncio.to_thread(self.local.writes.read_route_snapshot, call.agent)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _not_home(None)
        if target.host_node != local:
            return _not_home(target.host_node)
        status, body, _ = await self.local.apply(
            call.action,
            call.agent,
            canonical_json(dict[str, object](call.values)),
            self.local.scope(),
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


def _action_timeout_s(action: UserAction) -> float:
    if action in _FILE_ACTIONS:
        return _FILE_IDLE_TIMEOUT
    return CATALOGUE_CHECK_TIMEOUT_S if action == "configure" else _EXCHANGE_TIMEOUT


def _action_request_limit(action: UserAction) -> int:
    return RESTART_REQUEST_LIMIT if action == "configure" else MAX_USER_REQUEST
