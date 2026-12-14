import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.owner_write import (
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.agents.messages.quote import OwnerChatQuote, owner_chat_payload
from base.agents.upload_delivery.owner_attachments import inbound_attachments
from base.api_contracts.live_chat import ChatViewState, LiveSubagent, is_chat_view_action
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
)
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.telemetry.owner_telemetry import record_peer_rpc, record_roster_fanout
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AgentMessageScope,
    signed_message_packet,
)
from services.agent_runner.agent_host.invocation.owner_local import (
    OwnerLocalWrites,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

from ..config import NodeConfig
from .operator_activity import OperatorActivity
from .operator_roster import ReadWorkerObservations, collect_roster
from .operator_wire import (
    MAX_OPERATOR_REPLY,
    MAX_OPERATOR_REQUEST,
    OPERATOR_PEER_PATH,
    OPERATOR_REPLY,
    LiveOperations,
    LiveOperatorAgent,
    OperatorAction,
    OperatorCall,
    OperatorPeerGrant,
    OperatorQuery,
    OperatorReply,
    ScopedOperatorCall,
    WorkerObservation,
    accept_operator_call,
    decode_operator_packet,
    encode_operator_packet,
    live_operations,
    operator_attempt,
    operator_permission,
    permits_operator_payload,
    require_operator_scope,
    verify_operator_grant,
)

type JSONAnswer = tuple[int, bytes, str]
type ApplyOperator = Callable[
    [OperatorAction, UUID, int, bytes, OwnerScopeCheck], Awaitable[JSONAnswer]
]


class ReadActivity(Protocol):
    async def __call__(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        authorize: OwnerScopeCheck,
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


def _verify_effect(
    grant: OperatorPeerGrant,
    action: OperatorAction,
    request: dict[str, JsonValue],
    reply: OperatorReply,
) -> None:
    if reply.status != 200 or action in {
        "timeline",
        "workspace_document",
        "workspace_files",
        "questions",
        "activity",
    }:
        return
    if action == "attachment" and request.get("mode") != "send":
        return
    if reply.values.get("agent") != str(grant.agent):
        raise PeerContractError("operator effect confirms a different Agent")
    generation = reply.values.get("generation")
    if type(generation) is not int or not 0 <= generation <= grant.generation:
        raise PeerContractError("operator effect confirms an invalid generation")
    if action == "cancel":
        _verify_cancel_receipt(grant, request, reply.values, generation)
    elif action == "answer_questions":
        _verify_question_receipt(grant, request, reply.values, generation)
    elif action in {"send", "attachment"}:
        _verify_send_receipt(grant, request, reply.values, generation)
    elif is_chat_view_action(action):
        _verify_view_receipt(grant, request, reply.values, generation)


def _verify_view_receipt(
    grant: OperatorPeerGrant,
    request: dict[str, JsonValue],
    values: dict[str, JsonValue],
    generation: int,
) -> None:
    command = request.get("command")
    if (
        generation != grant.generation
        or not isinstance(command, dict)
        or values.get("operation_key") != command.get("operation_key")
    ):
        raise PeerContractError("operator effect confirms a different Chat view change")
    _ = ChatViewState.model_validate(values.get("chat_view"))


def _verify_question_receipt(
    grant: OperatorPeerGrant,
    request: dict[str, JsonValue],
    values: dict[str, JsonValue],
    generation: int,
) -> None:
    inbox_id = values.get("inbox_id")
    if (
        generation != grant.generation
        or type(inbox_id) is not int
        or inbox_id <= 0
        or values.get("operation_key") != request.get("operation_key")
    ):
        raise PeerContractError("Operator question response has a different receipt")


def _verify_cancel_receipt(
    grant: OperatorPeerGrant,
    request: dict[str, JsonValue],
    values: dict[str, JsonValue],
    generation: int,
) -> None:
    if (
        generation != grant.generation
        or values.get("inbox_id_decimal") != request.get("inbox_id")
        or type(values.get("cancel_requested")) is not bool
    ):
        raise PeerContractError("operator cancellation confirms a different turn")


def _verified_attachment_payload(
    request: dict[str, JsonValue], values: dict[str, JsonValue], quote: OwnerChatQuote | None
) -> str | None:
    if request.get("mode") != "send":
        return owner_chat_payload(quote)
    payload = values.get("attachment_payload")
    if not isinstance(payload, str):
        raise PeerContractError("operator attachment receipt does not include its payload")
    files = inbound_attachments(payload)
    if not files or [str(file.id) for file in files] != request.get("attachment_ids"):
        raise PeerContractError("operator attachment receipt differs from the requested files")
    if payload != owner_chat_payload(quote, [file.model_dump(mode="json") for file in files]):
        raise PeerContractError("operator attachment receipt differs from the requested quote")
    return payload


def _verify_send_receipt(
    grant: OperatorPeerGrant,
    request: dict[str, JsonValue],
    values: dict[str, JsonValue],
    generation: int,
) -> None:
    raw_key, content = request.get("operation_key"), request.get("content")
    if not isinstance(raw_key, str) or not isinstance(content, str):
        raise PeerContractError("operator send is missing its content or operation key")
    key = OperationKey(raw_key)
    principal = OriginPrincipal(f"operator:{grant.cluster}")
    raw_quote = request.get("quote")
    quote = None if raw_quote is None else OwnerChatQuote.model_validate(raw_quote)
    payload = _verified_attachment_payload(request, values, quote)
    expected = InboundRequest(
        grant.agent, grant.generation, principal, key, "chat", content, payload
    )
    inbox_id, inserted = values.get("inbox_id"), values.get("inserted")
    if (
        values.get("operation_key") != raw_key
        or values.get("digest") != request_digest(expected)
        or values.get("inbox_operation_id") != inbox_operation_id(grant.agent, principal, key)
        or type(inbox_id) is not int
        or inbox_id <= 0
        or type(inserted) is not bool
        or (inserted and generation != grant.generation)
    ):
        raise PeerContractError("operator send receipt does not match the operation")


@dataclass(frozen=True, slots=True)
class OperatorRelay:
    writes: OwnerLocalWrites
    apply: ApplyOperator
    grants: tuple[OperatorPeerGrant, ...]
    exchange: AgentMessagePeerExchange | None
    sign: Callable[[bytes], bytes] | None
    nonce: Callable[[], str] | None
    now: Callable[[], datetime]
    activity: ReadActivity
    local_children: ReadWorkerObservations
    roster_deadline: float = 3.5

    def _bound_scope(
        self, grant: OperatorPeerGrant, target: PlacementPrefix, action: OperatorQuery
    ) -> OwnerScopeCheck:
        def authorize(trust: ClusterTrust, state: AuthorityState) -> None:
            _ = trust.require_active(grant.ingress)
            _ = trust.require_active(grant.audience)
            if not state.writable or state.placement != target:
                raise NotCurrentOwnerError("operator placement changed during authorization")
            require_operator_scope(grant, state.placement, action)

        return authorize

    async def _remote(
        self,
        grant: OperatorPeerGrant,
        trust: ClusterTrust,
        target: PlacementPrefix,
        action: OperatorQuery,
        values: dict[str, JsonValue],
        *,
        roster: bool = False,
    ) -> OperatorReply:
        started = self.now()
        rpc_status: int | str = "error"
        try:
            answer = await self._remote_exchange(
                grant, trust, target, action, values, roster=roster
            )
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
        trust: ClusterTrust,
        target: PlacementPrefix,
        action: OperatorQuery,
        values: dict[str, JsonValue],
        *,
        roster: bool = False,
    ) -> OperatorReply:
        if self.exchange is None or self.sign is None or self.nonce is None:
            raise ConnectionError("operator relay has no enrolled peer exchange")
        attempt = operator_attempt(
            grant, target, trust, action, values, self.nonce(), self.now(), self.sign
        )
        outgoing = encode_operator_packet(attempt.packet)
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
            current_trust = trust
        else:
            current_trust, current_target, _ = await asyncio.to_thread(
                self.writes.read_route_snapshot, grant.agent
            )
        if target != current_target:
            raise NotCurrentOwnerError("operator relay placement changed while awaiting the reply")
        try:
            return attempt.answer(current_trust, decode_operator_packet(reply))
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
        except NotCurrentOwnerError:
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
        if grant is None and target.owner_node == self.writes.node.local_node:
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
        _verify_effect(grant, action, values, answer)
        return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT

    @staticmethod
    def _matching_route(
        grants: list[OperatorPeerGrant], target: PlacementPrefix
    ) -> OperatorPeerGrant | None:
        return next(
            (
                grant
                for grant in grants
                if grant.audience == target.owner_node and grant.generation == target.generation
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
                self.writes, self.grants, self._activity, self.local_children, self.roster_deadline
            )
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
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
        payload: dict[str, object] = {"agents": _visible_roster(current, local_children)}
        if incomplete:
            payload["incomplete_nodes"] = sorted(incomplete)
        return 200, canonical_json(payload), _JSON_CONTENT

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
            if (row.agent, row.generation, row.node, row.capabilities) != (
                grant.agent,
                grant.generation,
                grant.audience,
                live_operations(grant),
            ):
                raise PeerContractError("operator activity differs from its granted scope")
            return row
        except PeerHTTPStatusError as error:
            if error.status >= 500:
                raise
            return None
        except (NotCurrentOwnerError, SQLiteError, ValueError):
            return None

    async def receive(self, raw: bytes) -> JSONAnswer:
        node, sign = self.writes.node.local_node, self.sign
        if sign is None:
            return _PEER_REFUSED
        try:
            if len(raw) > MAX_OPERATOR_REQUEST:
                return 413, b'{"error":"operator relay request exceeds its limit"}', _JSON_CONTENT
            packet = decode_operator_packet(raw)
            envelope = packet.envelope
            grant = next(
                (
                    grant
                    for grant in self.grants
                    if (grant.ingress, grant.audience, grant.agent, grant.generation)
                    == (envelope.sender_node, node, envelope.agent, envelope.generation)
                ),
                None,
            )
            if grant is None or grant.ingress == node:
                return _PEER_REFUSED
            trust, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, grant.agent)
            call = accept_operator_call(trust, grant, target, packet, node=node, now=self.now())
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
            return _PEER_REFUSED

        def authorize(current: ClusterTrust, state: AuthorityState) -> None:
            if not state.writable:
                raise NotCurrentOwnerError("operator relay requires the active owner")
            try:
                _ = accept_operator_call(
                    current, grant, state.placement, packet, node=node, now=self.now()
                )
            except ValueError as error:
                raise NotCurrentOwnerError("operator relay authority changed") from error

        status, body, _ = await self._execute_call(grant, call, authorize)
        try:
            trust, current, _ = await asyncio.to_thread(
                self.writes.read_route_snapshot, grant.agent
            )
            _ = accept_operator_call(trust, grant, current, packet, node=node, now=self.now())
            values = _JSON_OBJECT.validate_json(body)
            answer = OperatorReply.model_validate(
                {"attempt": packet.attempt_digest, "status": status, "values": values}
            )
            response = encode_operator_packet(
                signed_message_packet(
                    sign,
                    AgentMessageScope(
                        grant.cluster, node, grant.ingress, grant.agent, grant.generation
                    ),
                    action=OPERATOR_REPLY,
                    body=answer.wire(),
                )
            )
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        if len(response) > MAX_OPERATOR_REPLY:
            return _UNAVAILABLE
        return 200, response, _JSON_CONTENT

    async def _execute_call(
        self, grant: OperatorPeerGrant, call: OperatorCall, authorize: OwnerScopeCheck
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
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
            return _UNAVAILABLE
        if row is None:
            return 404, b'{"error":"operator activity requires a runnable Agent"}', _JSON_CONTENT
        if call.values == _LEGACY_ROSTER_CAPABILITY:
            return 200, _legacy_roster_wire(row), _JSON_CONTENT
        return 200, row.wire(), _JSON_CONTENT


def _legacy_roster_wire(row: LiveOperatorAgent) -> bytes:
    counts = {"active_shells_count", "active_schedules_count", "active_workers_count"}
    value = row.model_dump(
        mode="json",
        exclude={
            "worker_observations": True,
            "harness_workers_count": True,
            "active_shells_count": True,
            "worker": counts,
        },
    )
    direct = [
        item.worker.model_dump(mode="json", exclude=counts)
        for item in row.worker_observations or ()
        if item.parent == row.agent
    ]
    if direct:
        value["subagents"] = direct
    return canonical_json(value)


def configure_operator_relay(
    config: NodeConfig,
    writes: OwnerLocalWrites,
    trust: ClusterTrust,
    apply: ApplyOperator,
    activity: OperatorActivity,
    *,
    transport: tuple[AgentMessagePeerExchange, Callable[[bytes], bytes]] | None,
    nonce: Callable[[], str] | None,
    now: Callable[[], datetime],
) -> OperatorRelay | None:
    if not config.operator_peer_grants:
        return None
    grants = load_operator_grants(
        tuple(grant.evidence() for grant in config.operator_peer_grants), trust, node=config.node
    )
    if (transport is None or nonce is None) and any(
        grant.ingress != grant.audience for grant in grants
    ):
        raise ValueError("Remote operator relay needs an enrolled peer listener and request nonce")
    if config.peer is not None and any(
        grant.ingress == config.node
        and grant.audience != config.node
        and grant.audience not in config.peer.endpoints
        for grant in grants
    ):
        raise ValueError("operator relay grant has no enrolled peer endpoint")
    exchange, sign = transport if transport is not None else (None, None)
    return OperatorRelay(
        writes, apply, grants, exchange, sign, nonce, now, activity.read, activity.children
    )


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


def _visible_roster(
    entries: dict[UUID, LiveOperatorAgent],
    local_children: tuple[WorkerObservation, ...],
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
    return visible
