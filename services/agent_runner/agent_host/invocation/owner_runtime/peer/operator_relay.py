import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import JsonValue, TypeAdapter, ValidationError

from base.agents.inbox.owner_write import (
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
)
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AgentMessageScope,
    signed_message_packet,
)
from services.agent_runner.agent_host.invocation.owner_local import (
    OwnerLocalWrites,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

from .operator_wire import (
    MAX_OPERATOR_REPLY,
    MAX_OPERATOR_REQUEST,
    OPERATOR_PEER_PATH,
    OPERATOR_REPLY,
    OperatorAction,
    OperatorPeerGrant,
    OperatorReply,
    accept_operator_call,
    decode_operator_packet,
    encode_operator_packet,
    operator_attempt,
    verify_operator_grant,
)

type JSONAnswer = tuple[int, bytes, str]
type ApplyOperator = Callable[
    [OperatorAction, UUID, int, bytes, OwnerScopeCheck], Awaitable[JSONAnswer]
]

_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_CONTENT = "application/json"
_EXCHANGE_TIMEOUT = 5.0
_UNAVAILABLE: JSONAnswer = (
    503,
    b'{"error":"operator peer unavailable; operation outcome may be unconfirmed"}',
    _JSON_CONTENT,
)
_PEER_REFUSED: JSONAnswer = (403, b'{"error":"operator peer proof refused"}', _JSON_CONTENT)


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
    if reply.status != 200 or action == "timeline":
        return
    if reply.values.get("agent") != str(grant.agent):
        raise PeerContractError("operator effect confirms a different Agent")
    generation = reply.values.get("generation")
    if type(generation) is not int or not 0 <= generation <= grant.generation:
        raise PeerContractError("operator effect confirms an invalid generation")
    if action == "cancel":
        _verify_cancel_receipt(grant, request, reply.values, generation)
    else:
        _verify_send_receipt(grant, request, reply.values, generation)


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
    expected = InboundRequest(grant.agent, grant.generation, principal, key, "chat", content)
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
    exchange: AgentMessagePeerExchange
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    now: Callable[[], datetime]

    async def forward(self, action: OperatorAction, agent: UUID, raw: bytes) -> JSONAnswer | None:
        node = self.writes.node.local_node
        configured = [
            grant for grant in self.grants if grant.ingress == node and grant.agent == agent
        ]
        if not configured:
            return None
        try:
            trust, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, agent)
            if target.owner_node == node:
                return None
            grant = next(
                (
                    grant
                    for grant in configured
                    if grant.audience == target.owner_node and grant.generation == target.generation
                ),
                None,
            )
            if grant is None or action not in grant.actions:
                return (
                    404,
                    b'{"error":"operator relay is not granted for this Agent"}',
                    _JSON_CONTENT,
                )
            values = _JSON_OBJECT.validate_json(raw)
            attempt = operator_attempt(
                grant, target, trust, action, values, self.nonce(), self.now(), self.sign
            )
            outgoing = encode_operator_packet(attempt.packet)
            if len(outgoing) > MAX_OPERATOR_REQUEST:
                return 400, b'{"error":"operator relay request exceeds its limit"}', _JSON_CONTENT
            async with asyncio.timeout(_EXCHANGE_TIMEOUT):
                incoming = await self.exchange.post_peer(
                    grant.audience, OPERATOR_PEER_PATH, outgoing, limit=MAX_OPERATOR_REPLY
                )
            confirmed_trust, confirmed_target, _ = await asyncio.to_thread(
                self.writes.read_route_snapshot, agent
            )
            if target != confirmed_target:
                return _UNAVAILABLE
            answer = attempt.answer(confirmed_trust, decode_operator_packet(incoming))
            _verify_effect(grant, action, values, answer)
            return answer.status, canonical_json(dict[str, object](answer.values)), _JSON_CONTENT
        except (
            ConnectionError,
            NotCurrentOwnerError,
            PeerContractError,
            ValidationError,
            ValueError,
        ):
            return _UNAVAILABLE

    async def receive(self, raw: bytes) -> JSONAnswer:
        node = self.writes.node.local_node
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
            if grant is None:
                return _PEER_REFUSED
            trust, target, _ = await asyncio.to_thread(self.writes.read_route_snapshot, grant.agent)
            call = accept_operator_call(trust, grant, target, packet, node=node, now=self.now())
        except (NotCurrentOwnerError, OSError, SQLiteError, ValueError):
            return _PEER_REFUSED

        def authorize(current: ClusterTrust, placement: PlacementPrefix) -> None:
            try:
                _ = accept_operator_call(
                    current, grant, placement, packet, node=node, now=self.now()
                )
            except ValueError as error:
                raise NotCurrentOwnerError("operator relay authority changed") from error

        status, body, _ = await self.apply(
            call.action,
            grant.agent,
            grant.generation,
            canonical_json(dict[str, object](call.values)),
            authorize,
        )
        try:
            trust, current, _ = await asyncio.to_thread(
                self.writes.read_route_snapshot, grant.agent
            )
            authorize(trust, current)
            values = _JSON_OBJECT.validate_json(body)
            answer = OperatorReply.model_validate(
                {"attempt": packet.attempt_digest, "status": status, "values": values}
            )
            response = encode_operator_packet(
                signed_message_packet(
                    self.sign,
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
