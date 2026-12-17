import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.placement import PlacementPrefix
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
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ..config import NodeConfig
from .operator_activity import OperatorActivity
from .operator_roster import (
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
    OPERATOR_PEER_PATH,
    LiveOperations,
    LiveOperatorAgent,
    OperatorAction,
    OperatorCall,
    OperatorPeerGrant,
    OperatorQuery,
    OperatorReply,
    ScopedOperatorCall,
    WorkerObservation,
    live_operations,
    operator_permission,
    permits_operator_payload,
    require_operator_scope,
    verify_operator_grant,
)

type JSONAnswer = tuple[int, bytes, str]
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
_SCHEDULE_CAPABILITY: dict[str, JsonValue] = {"active_schedules": True}
_LEGACY_ROSTER_CAPABILITY: dict[str, JsonValue] = {"active_schedules": True, "subagents": True}
_ROSTER_CAPABILITY: dict[str, JsonValue] = {**_LEGACY_ROSTER_CAPABILITY, "worker_activity": True}
_UNAVAILABLE: JSONAnswer = (
    503,
    b'{"error":"operator peer unavailable; operation outcome may be unconfirmed"}',
    _JSON_CONTENT,
)
_SCOPE_REFUSED: JSONAnswer = (
    404,
    b'{"error":"operator relay is not granted for this Agent"}',
    _JSON_CONTENT,
)
_PEER_REFUSED: JSONAnswer = (403, b'{"error":"operator peer proof refused"}', _JSON_CONTENT)


class OperatorReplyVerificationError(PeerContractError):
    pass


def load_operator_grants(
    documents: tuple[tuple[bytes, bytes], ...], trust: ClusterTrust, *, node: str
) -> tuple[OperatorPeerGrant, ...]:
    grants = tuple(verify_operator_grant(trust, *doc) for doc in documents)
    scopes = {(grant.ingress, grant.audience, grant.agent, grant.generation) for grant in grants}
    if len(scopes) != len(grants) or any(node not in (g.ingress, g.audience) for g in grants):
        raise PeerContractError("operator relay grants repeat a scope or name other Nodes")
    return grants


@dataclass(frozen=True, slots=True)
class OperatorRelay:
    writes: HostLocalWrites
    apply: ApplyOperator
    grants: tuple[OperatorPeerGrant, ...]
    exchange: AgentMessagePeerExchange | None
    now: Callable[[], datetime]
    activity: ReadActivity
    local_children: ReadWorkerObservations
    roster_deadline: float = 3.5
    remote_children: ReadRemoteWorkerObservations | None = None
    peer_nodes: frozenset[str] = frozenset()
    external_rows: ReadExternalRosterRows | None = None

    def _bound_scope(
        self, grant: OperatorPeerGrant, target: PlacementPrefix, action: OperatorQuery
    ) -> HostScopeCheck:
        def authorize(trust: ClusterTrust, state: AuthorityState) -> None:
            _ = trust.require_active(grant.ingress)
            _ = trust.require_active(grant.audience)
            if not state.writable or state.placement != target:
                raise NotCurrentHostError("operator placement changed during authorization")
            require_operator_scope(grant, state.placement, action)

        return authorize

    async def _remote(
        self,
        grant: OperatorPeerGrant,
        _trust: ClusterTrust,
        target: PlacementPrefix,
        action: OperatorQuery,
        values: dict[str, JsonValue],
        *,
        roster: bool = False,
    ) -> OperatorReply:
        started = self.now()
        rpc_status: int | str = "error"
        try:
            answer = await self._remote_exchange(grant, target, action, values, roster=roster)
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
                target_node=grant.audience,
                route=f"{OPERATOR_PEER_PATH}:{action}",
                status=rpc_status,
                latency_ms=latency_ms,
            )

    async def _remote_exchange(
        self,
        grant: OperatorPeerGrant,
        target: PlacementPrefix,
        action: OperatorQuery,
        values: dict[str, JsonValue],
        *,
        roster: bool = False,
    ) -> OperatorReply:
        if self.exchange is None:
            raise ConnectionError("operator relay has no enrolled peer exchange")
        require_operator_scope(grant, target, action)
        if action != "capabilities" and not permits_operator_payload(grant, action, values):
            raise PeerContractError("This operator request requires the timeline scope")
        outgoing = OperatorCall(
            ingress=grant.ingress,
            agent=grant.agent,
            generation=grant.generation,
            action=action,
            values=values,
        ).wire()
        if len(outgoing) > MAX_OPERATOR_REQUEST:
            raise ValueError("operator relay request exceeds its limit")
        async with asyncio.timeout(_EXCHANGE_TIMEOUT):
            reply = await self.exchange.post_peer(
                grant.audience, OPERATOR_PEER_PATH, outgoing, limit=MAX_OPERATOR_REPLY
            )
        if roster:
            current_target, _ = await asyncio.to_thread(
                self.writes.read_route_evidence, grant.agent
            )
        else:
            _, current_target, _ = await asyncio.to_thread(
                self.writes.read_route_snapshot, grant.agent
            )
        if target != current_target:
            raise NotCurrentHostError("operator relay placement changed while awaiting the reply")
        try:
            return OperatorReply.model_validate_json(reply)
        except ValueError as error:
            raise OperatorReplyVerificationError(
                "operator reply proof could not be verified"
            ) from error

    async def scoped(self, raw: bytes) -> JSONAnswer:
        try:
            call = ScopedOperatorCall.model_validate_json(raw)
            if call.values.get("agent") != str(call.agent):
                return 400, b'{"error":"operator request targets a different Agent"}', _JSON_CONTENT
        except ValueError:
            return 400, b'{"error":"invalid operator request"}', _JSON_CONTENT
        return (
            await self.forward(
                call.action,
                call.agent,
                canonical_json(dict[str, object](call.values)),
                expected_generation=call.generation,
            )
            or _SCOPE_REFUSED
        )

    async def forward(
        self,
        action: OperatorAction,
        agent: UUID,
        raw: bytes,
        *,
        expected_generation: int | None = None,
    ) -> JSONAnswer | None:
        node = self.writes.node.local_node
        configured = [
            grant for grant in self.grants if grant.ingress == node and grant.agent == agent
        ]
        if not configured:
            return None
        try:
            return await self._forward_configured(
                action, agent, raw, configured, expected_generation
            )
        except NotCurrentHostError:
            if action == "workspace_files":
                return 409, b'{"code":"file_generation_changed"}', _JSON_CONTENT
            return _UNAVAILABLE
        except OperatorReplyVerificationError:
            if action == "workspace_files":
                return _PEER_REFUSED
            return _UNAVAILABLE
        except (OSError, SQLiteError, ValueError):
            return _UNAVAILABLE

    async def _forward_configured(
        self,
        action: OperatorAction,
        agent: UUID,
        raw: bytes,
        configured: list[OperatorPeerGrant],
        expected_generation: int | None,
    ) -> JSONAnswer | None:
        trust, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, agent)
        grant = self._matching_route(configured, target)
        if expected_generation is not None and target.generation != expected_generation:
            return 409, b'{"error":"operator placement has changed"}', _JSON_CONTENT
        if grant is None and target.host_node == self.writes.node.local_node:
            return None
        if grant is None or operator_permission(action) not in grant.actions:
            return _SCOPE_REFUSED
        return await self._dispatch(grant, trust, target, action, raw)

    async def _dispatch(
        self,
        grant: OperatorPeerGrant,
        trust: ClusterTrust,
        target: PlacementPrefix,
        action: OperatorAction,
        raw: bytes,
    ) -> JSONAnswer:
        values = _JSON_OBJECT.validate_json(raw)
        if not permits_operator_payload(grant, action, values):
            return _SCOPE_REFUSED
        if grant.audience == self.writes.node.local_node:
            return await self.apply(
                action, grant.agent, grant.generation, raw, self._bound_scope(grant, target, action)
            )
        answer = await self._remote(grant, trust, target, action, values)
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    @staticmethod
    def _matching_route(
        grants: list[OperatorPeerGrant], target: PlacementPrefix
    ) -> OperatorPeerGrant | None:
        return next(
            (
                grant
                for grant in grants
                if grant.audience == target.host_node and grant.generation == target.generation
            ),
            None,
        )

    async def live_roster(self, raw: bytes) -> JSONAnswer:
        try:
            parameters = _JSON_OBJECT.validate_json(raw)
        except ValueError:
            parameters = None
        if parameters != {}:
            return 400, b'{"error":"operator live roster takes no parameters"}', _JSON_CONTENT
        started = self.now()
        try:
            current, local_children, incomplete = await collect_roster(
                self.writes,
                self.grants,
                self._activity,
                self.local_children,
                self.roster_deadline,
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
                current, (*local_children, *external_children), external_agents=external
            )
        }
        if incomplete:
            payload["incomplete_nodes"] = sorted(incomplete)
        return 200, canonical_json(payload), _JSON_CONTENT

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

    async def _activity(
        self, grant: OperatorPeerGrant, trust: ClusterTrust, target: PlacementPrefix
    ) -> LiveOperatorAgent | None:
        try:
            if grant.audience == self.writes.node.local_node:
                return await self.activity(
                    grant.agent,
                    live_operations(grant),
                    self._bound_scope(grant, target, "capabilities"),
                    include_schedules=True,
                    include_workers=True,
                    trust=trust,
                )
            reply = await self._remote(
                grant, trust, target, "capabilities", _ROSTER_CAPABILITY, roster=True
            )
            for options in (_LEGACY_ROSTER_CAPABILITY, _SCHEDULE_CAPABILITY, {}):
                if reply.status != 400:
                    break
                reply = await self._remote(
                    grant, trust, target, "capabilities", options, roster=True
                )
            if reply.status >= 500:
                raise ConnectionError(f"operator capabilities failed with status {reply.status}")
            if reply.status != 200:
                return None
            row = LiveOperatorAgent.model_validate_json(
                canonical_json(dict[str, object](reply.values))
            )
            expected_capabilities = live_operations(grant)
            capabilities = (
                row.capabilities.model_copy(update={"activity": expected_capabilities.activity})
                if row.capabilities.activity is None
                else row.capabilities
            )
            if (row.agent, row.generation, row.node, capabilities) != (
                grant.agent,
                grant.generation,
                grant.audience,
                expected_capabilities,
            ):
                raise PeerContractError("operator activity differs from its granted scope")
            if capabilities != row.capabilities:
                row = row.model_copy(update={"capabilities": capabilities})
            return row
        except PeerHTTPStatusError as error:
            if error.status >= 500:
                raise
            return None
        except (NotCurrentHostError, SQLiteError, ValueError):
            return None

    async def receive(self, raw: bytes) -> JSONAnswer:
        node = self.writes.node.local_node
        try:
            if len(raw) > MAX_OPERATOR_REQUEST:
                return 413, b'{"error":"operator relay request exceeds its limit"}', _JSON_CONTENT
            call = OperatorCall.model_validate_json(raw)
            grant = next(
                (
                    grant
                    for grant in self.grants
                    if (grant.ingress, grant.audience, grant.agent, grant.generation)
                    == (call.ingress, node, call.agent, call.generation)
                ),
                None,
            )
            if grant is None or grant.ingress == node:
                return _PEER_REFUSED
            _, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, grant.agent)
            require_operator_scope(grant, target, call.action)
            if call.action != "capabilities" and not permits_operator_payload(
                grant, call.action, call.values
            ):
                return _PEER_REFUSED
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _PEER_REFUSED

        def authorize(current: ClusterTrust, state: AuthorityState) -> None:
            _ = current.require_active(grant.ingress)
            _ = current.require_active(grant.audience)
            if not state.writable:
                raise NotCurrentHostError("operator relay requires the active owner")
            try:
                require_operator_scope(grant, state.placement, call.action)
            except ValueError as error:
                raise NotCurrentHostError("operator relay authority changed") from error

        status, body, _ = await self._execute_call(grant, call, authorize)
        try:
            values = _JSON_OBJECT.validate_json(body)
            response = OperatorReply.model_validate({"status": status, "values": values}).wire()
        except ValueError:
            return _UNAVAILABLE
        if len(response) > MAX_OPERATOR_REPLY:
            return _UNAVAILABLE
        return 200, response, _JSON_CONTENT

    async def _execute_call(
        self, grant: OperatorPeerGrant, call: OperatorCall, authorize: HostScopeCheck
    ) -> JSONAnswer:
        if call.action != "capabilities":
            return await self.apply(
                call.action,
                grant.agent,
                grant.generation,
                canonical_json(dict[str, object](call.values)),
                authorize,
            )
        if call.values and (
            call.values.keys()
            not in (
                _SCHEDULE_CAPABILITY.keys(),
                _LEGACY_ROSTER_CAPABILITY.keys(),
                _ROSTER_CAPABILITY.keys(),
            )
            or any(option is not True for option in call.values.values())
        ):
            return 400, b'{"error":"invalid operator activity options"}', _JSON_CONTENT
        try:
            row = await self.activity(
                grant.agent,
                live_operations(grant),
                authorize,
                include_schedules=call.values.get("active_schedules") is True,
                include_workers=call.values.get("subagents") is True,
            )
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        if row is None:
            return 404, b'{"error":"operator activity requires a runnable Agent"}', _JSON_CONTENT
        if call.values == _LEGACY_ROSTER_CAPABILITY:
            return 200, _legacy_roster_wire(row), _JSON_CONTENT
        return 200, canonical_json(row.model_dump(mode="json")), _JSON_CONTENT


def _legacy_roster_wire(row: LiveOperatorAgent) -> bytes:
    counts = {"active_shells_count", "active_schedules_count", "active_workers_count"}
    legacy_worker_fields = counts | {"source", "external_id", "started_at"}
    value = row.model_dump(
        mode="json",
        exclude={
            "worker_observations": True,
            "shells": True,
            "active_shells_count": True,
            "active_workers_count": True,
            "parent_alias": True,
            "subagents": True,
            "worker": legacy_worker_fields,
        },
    )
    direct = [
        item.worker.model_dump(mode="json", exclude=legacy_worker_fields)
        for item in row.worker_observations or ()
        if item.parent == row.agent
    ]
    if direct:
        value["subagents"] = direct
    return canonical_json(value)


def configure_operator_relay(
    config: NodeConfig,
    writes: HostLocalWrites,
    trust: ClusterTrust,
    apply: ApplyOperator,
    activity: OperatorActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    remote_children: ReadRemoteWorkerObservations | None = None,
    external_rows: ReadExternalRosterRows | None = None,
) -> OperatorRelay | None:
    if not config.operator_peer_grants:
        return None
    grants = load_operator_grants(
        tuple(grant.evidence() for grant in config.operator_peer_grants), trust, node=config.node
    )
    if exchange is None and any(grant.ingress != grant.audience for grant in grants):
        raise ValueError("Remote operator relay needs an enrolled peer listener")
    if config.peer is not None and any(
        grant.ingress == config.node
        and grant.audience != config.node
        and grant.audience not in config.peer.endpoints
        for grant in grants
    ):
        raise ValueError("operator relay grant has no enrolled peer endpoint")
    peer_nodes: frozenset[str] = (
        frozenset(config.peer.endpoints) if config.peer is not None else frozenset()
    )
    return OperatorRelay(
        writes,
        apply,
        grants,
        exchange,
        now,
        activity.read,
        activity.children,
        remote_children=remote_children,
        peer_nodes=peer_nodes,
        external_rows=external_rows,
    )


def configure_operator_peers(
    config: NodeConfig,
    writes: HostLocalWrites,
    trust: ClusterTrust,
    apply: ApplyOperator,
    activity: OperatorActivity,
    *,
    exchange: AgentMessagePeerExchange | None,
    now: Callable[[], datetime],
    external_rows: ReadExternalRosterRows | None = None,
) -> tuple[OperatorWorkersPeer | None, OperatorRelay | None]:
    workers = build_operator_workers(config.node, activity, exchange)
    relay = configure_operator_relay(
        config,
        writes,
        trust,
        apply,
        activity,
        exchange=exchange,
        now=now,
        remote_children=None if workers is None else workers.query,
        external_rows=external_rows,
    )
    return workers, relay


class UserSendObserver(Protocol):
    def __call__(self, agent: UUID, *, operation_key: str | None = None) -> None: ...


_RELAY_LOG = logging.getLogger(__name__)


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
