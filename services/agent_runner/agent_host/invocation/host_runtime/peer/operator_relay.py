import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Literal, Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import (
    NotCurrentHostError,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.agent_roster import RosterAgent
from base.cluster.authority.generation import PLACEMENT_GENERATION
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
)
from base.daemon.health import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.telemetry.host_telemetry import record_peer_rpc, record_roster_fanout
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostRoute,
    RosterCache,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ..config import NodeConfig
from .directory import PeerDirectory
from .operator_activity import OperatorActivity, WorkerIdentity
from .operator_roster import (
    AgentRoute,
    OperatorWorkersPeer,
    ReadExternalRosterRows,
    ReadRemoteWorkerObservations,
    ReadWorkerObservations,
    build_operator_workers,
    collect_roster,
    external_roster_roots,
    visible_roster,
)
from .operator_wire import (
    MAX_OPERATOR_REPLY,
    MAX_OPERATOR_REQUEST,
    OPERATOR_AGENTS_PATH,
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
    PeerOperatorRequest,
    PeerRosterReply,
    RosterFocus,
    ScopedOperatorCall,
    WorkerObservation,
    live_operations,
)

type JSONAnswer = tuple[int, bytes, str]
type ReadAgentRows = Callable[[], Awaitable[tuple[RosterAgent, ...]]]
type ApplyOperator = Callable[
    [OperatorAction, UUID, int, bytes, HostScopeCheck], Awaitable[JSONAnswer]
]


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
_PLACEMENT_MOVED = "operator placement has changed"
_PEER_REFUSED: JSONAnswer = (403, b'{"error":"operator peer refused"}', _JSON_CONTENT)
_PLACEMENT_CHANGED: JSONAnswer = (
    409,
    b'{"error":"operator placement has changed"}',
    _JSON_CONTENT,
)


class OperatorReplyVerificationError(PeerContractError):
    pass


# meiva:note
# The authorization of an operator action applied on `local` at placement `generation` for a call
# that entered the cluster on `ingress` (the local node itself for a local caller): both nodes are
# active members and `local` still holds the writable placement at that generation.
def placement_scope(ingress: str, local: str, generation: int) -> HostScopeCheck:
    def authorize(trust: ClusterTrust, state: AuthorityState) -> None:
        _ = trust.require_active(ingress)
        _ = trust.require_active(local)
        if not state.writable or state.host_node != local or generation != PLACEMENT_GENERATION:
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
    placements: RosterCache[HostRoute] = field(default_factory=RosterCache[HostRoute], init=False)

    def __post_init__(self) -> None:
        if self.directory is None and self.exchange is not None:
            directory = PeerDirectory(self.exchange, self.writes.node.local_node, self.peer_nodes)
            object.__setattr__(self, "directory", directory)

    def _member_scope(self, ingress: str, generation: int) -> HostScopeCheck:
        return placement_scope(ingress, self.writes.node.local_node, generation)

    def _hosted_here(self, agent: UUID) -> bool:
        return agent in self.local_agents()

    async def _remote(
        self, route: AgentRoute, action: OperatorAction, values: dict[str, JsonValue]
    ) -> OperatorReply:
        started = self.now()
        rpc_status: int | str = "error"
        try:
            answer = await self._remote_exchange(route, action, values)
            rpc_status = answer.status
            return answer
        except PeerHTTPStatusError as error:
            rpc_status = error.status
            raise
        except Exception as error:
            rpc_status = type(error).__name__
            raise
        finally:
            latency_ms = max(0.0, (self.now() - started).total_seconds() * 1000.0)
            record_peer_rpc(
                self.writes.node.local_node,
                target_node=route.audience,
                route=f"{OPERATOR_PEER_PATH}:{action}",
                status=rpc_status,
                latency_ms=latency_ms,
            )

    async def _post(self, node: str, path: str, body: bytes) -> bytes:
        if self.exchange is None:
            raise ConnectionError("operator relay has no enrolled peer exchange")
        if len(body) > MAX_OPERATOR_REQUEST:
            raise ValueError("operator relay request exceeds its limit")
        async with asyncio.timeout(_EXCHANGE_TIMEOUT):
            return await self.exchange.post_peer(node, path, body, limit=MAX_OPERATOR_REPLY)

    async def _remote_exchange(
        self, route: AgentRoute, action: OperatorAction, values: dict[str, JsonValue]
    ) -> OperatorReply:
        outgoing = PeerOperatorRequest(
            ingress=self.writes.node.local_node,
            agent=route.agent,
            generation=route.generation,
            action=action,
            values=values,
        ).wire()
        reply = await self._post(route.audience, OPERATOR_PEER_PATH, outgoing)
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
        answer = await self.forward(
            call.action, call.agent, raw_values, expected_generation=call.generation
        )
        if answer is not None:
            return answer
        if not self._hosted_here(call.agent):
            return _NOT_FOUND
        return await self._apply_here(call.action, call.agent, call.generation, raw_values)

    async def _apply_here(
        self, action: OperatorAction, agent: UUID, generation: int, raw: bytes
    ) -> JSONAnswer:
        local = self.writes.node.local_node
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements((agent,)))
        )
        if not any(p.host_node == local and p.generation == generation for p in placements):
            return _PLACEMENT_CHANGED
        try:
            return await self.apply(
                action, agent, generation, raw, self._member_scope(local, generation)
            )
        except NotCurrentHostError:
            return _PLACEMENT_CHANGED

    async def forward(
        self,
        action: OperatorAction,
        agent: UUID,
        raw: bytes,
        *,
        expected_generation: int | None = None,
    ) -> JSONAnswer | None:
        """None when the Agent is hosted here (the local handler answers); else the peer's answer."""
        if self._hosted_here(agent) or self.exchange is None:
            return None
        try:
            return await self._forward_remote(action, agent, raw, expected_generation)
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
        expected_generation: int | None,
        *,
        refreshed: bool = False,
    ) -> JSONAnswer | None:
        directory = self.directory
        if directory is None:
            return None
        route = self._route(agent)
        unreachable: set[str] = set()
        if route is None or (
            expected_generation is not None and route.generation != expected_generation
        ):
            unreachable = await directory.refresh()
            route = self._route(agent)
            refreshed = True
        if route is None:
            return _UNAVAILABLE if unreachable else None
        if expected_generation is not None and route.generation != expected_generation:
            return _PLACEMENT_CHANGED
        values = _JSON_OBJECT.validate_json(raw)
        answer = await self._remote(route, action, values)
        if _stale_route(answer, expected_generation) and agent in directory.homes and not refreshed:
            directory.forget(agent)
            return await self._forward_remote(
                action, agent, raw, expected_generation, refreshed=True
            )
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    def _route(self, agent: UUID) -> AgentRoute | None:
        home = None if self.directory is None else self.directory.homes.get(agent)
        return None if home is None else AgentRoute(agent, home.node, home.generation)

    async def live_roster(self, raw: bytes) -> JSONAnswer:
        try:
            focus = _roster_focus(raw)
        except ValueError:
            return 400, b'{"error":"operator live roster takes only a focus"}', _JSON_CONTENT
        started = self.now()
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
            record_roster_fanout(
                self.writes.node.local_node,
                duration_ms=max(0.0, (self.now() - started).total_seconds() * 1000.0),
                agent_count=0,
                incomplete_nodes=(),
                outcome="error",
            )
            return _UNAVAILABLE
        record_roster_fanout(
            self.writes.node.local_node,
            duration_ms=max(0.0, (self.now() - started).total_seconds() * 1000.0),
            agent_count=len(current),
            incomplete_nodes=sorted(incomplete),
            outcome="ok",
        )
        external, external_children = await self._external_roster()
        payload: dict[str, object] = {
            "agents": visible_roster(
                current,
                (*local_children, *external_children),
                external_agents=external,
                focus=focus,
            )
        }
        if incomplete:
            payload["incomplete_nodes"] = sorted(incomplete)
        return 200, canonical_json(payload), _JSON_CONTENT

    async def warm(self) -> None:
        """Read every local placement once, so the first roster after a start is cheap too."""
        _ = await self._local_routes()

    async def _local_routes(self) -> list[AgentRoute]:
        local = self.writes.node.local_node
        agents = tuple(self.local_agents())
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements(agents, self.placements))
        )
        return [
            AgentRoute(p.agent, local, p.generation) for p in placements if p.host_node == local
        ]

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
                reply = PeerRosterReply.model_validate_json(raw)
            except (OSError, ValueError, TimeoutError):
                failed.add(node)
                return
            if reply.node == node and all(row.node == node for row in reply.agents):
                rosters[node] = reply.agents
            else:
                failed.add(node)

        if self.exchange is not None:
            async with asyncio.TaskGroup() as tasks:
                for node in sorted(self.peer_nodes - {self.writes.node.local_node}):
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
                reply = PeerAgentsReply.model_validate_json(raw)
            except (OSError, ValueError, TimeoutError) as error:
                _RELAY_LOG.warning("Peer %s did not list its agents: %r", node, error)
                failed.add(node)
                return
            if reply.node == node:
                rows[node] = reply.agents
            else:
                _RELAY_LOG.warning("Peer %s listed its agents as %s", node, reply.node)
                failed.add(node)

        if self.exchange is not None:
            async with asyncio.TaskGroup() as tasks:
                for node in sorted(self.peer_nodes - {self.writes.node.local_node}):
                    _ = tasks.create_task(ask(node))
        return rows, failed

    async def receive_agents(self, raw: bytes) -> JSONAnswer:
        if await self._member(raw) is None or self.agent_rows is None:
            return _PEER_REFUSED
        try:
            rows = await self.agent_rows()
        except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
            return _agents_failed(f"agent rows unavailable: {error}")
        reply = PeerAgentsReply(node=self.writes.node.local_node, agents=rows).wire()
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
            roots = external_roster_roots(rows)
            if not roots:
                return rows, ()
            async with asyncio.timeout(self.roster_deadline):
                return rows, await self.local_children(*roots, membership_verified=False)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError, TimeoutError):
            _RELAY_LOG.debug("External roster rows unavailable for the live roster")
            return (), ()

    async def _activity(self, route: AgentRoute, trust: ClusterTrust) -> LiveOperatorAgent | None:
        try:
            return await self.activity(
                route.agent,
                live_operations(),
                self._member_scope(self.writes.node.local_node, route.generation),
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
            agents=tuple(PeerHostedAgent(agent=r.agent, generation=r.generation) for r in routes),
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
        reply = PeerRosterReply(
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
                self._member_scope(ingress, route.generation),
                include_schedules=True,
                include_workers=True,
                trust=trust,
            )
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    async def receive(self, raw: bytes) -> JSONAnswer:
        local = self.writes.node.local_node
        try:
            if len(raw) > MAX_OPERATOR_REQUEST:
                return 413, b'{"error":"operator relay request exceeds its limit"}', _JSON_CONTENT
            call = PeerOperatorRequest.model_validate_json(raw)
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
        if call.generation != PLACEMENT_GENERATION:
            return _wrapped(409, _PLACEMENT_MOVED)
        status, body, _ = await self.apply(
            call.action,
            call.agent,
            call.generation,
            canonical_json(dict[str, object](call.values)),
            self._member_scope(call.ingress, call.generation),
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
# the Agent's host (`not_home`; an older peer says only `NOT_HOSTED_HERE`), or an older peer saw
# another placement generation for a caller that pinned none. Both are refused before the peer
# applies the action, so the relay refreshes the directory and asks once more.
def _stale_route(answer: OperatorReply, expected_generation: int | None) -> bool:
    error = answer.values.get("error")
    if answer.status == 404 and (
        answer.values.get("code") == _NOT_HOME or error == NOT_HOSTED_HERE
    ):
        return True
    return expected_generation is None and answer.status == 409 and error == _PLACEMENT_MOVED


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


def _wrapped(status: Literal[404, 409], error: str) -> JSONAnswer:
    return 200, OperatorReply(status=status, values={"error": error}).wire(), _JSON_CONTENT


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
    )


def configure_operator_peers(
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
