import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.inbox.owner_write import (
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.incarnation.owner_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    InterruptAgent,
    OwnerAgentCall,
    OwnerAgentResult,
    ReadAgentStatus,
    SpawnAgent,
)
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    authenticate_peer,
)
from base.host.net.peer_exchange import PeerHTTPStatusError

from ...agent_message_delivery import AgentMessageDelivery, PeerMessageExchange
from ...agent_message_wire import AgentMessagePacket, AgentMessageScope, signed_message_packet
from ...owner_local import OwnerLocalWrites
from ...owner_turn import OwnerTurnExecutor
from ...owner_turn_store import has_turn_schema, latest_turn
from ...owner_turn_types import OwnerScopeCheck, OwnerTurnStatus
from .agent_call_wire import (
    AGENT_CALL,
    AGENT_CALL_REPLY,
    AGENT_SPAWN,
    AGENT_SPAWN_REPLY,
    AgentCall,
    AgentCallReply,
    Interrupt,
    InterruptResult,
    LastMessage,
    LastMessageResult,
    RemoteSpawnCall,
    RemoteSpawnReply,
    Selection,
    Snapshot,
    TurnSnapshot,
)
from .agent_interrupt import interrupt_intent

type _Request = Snapshot | LastMessage | Interrupt
type _Reply = TurnSnapshot | LastMessageResult | InterruptResult
type _SourceClaim = Callable[[Connection, int], None]


class RemoteBirthHandler(Protocol):
    async def __call__(
        self,
        parent: UUID,
        parent_alias: int | None,
        request: SpawnAgent,
        scope: Callable[[], AbstractContextManager[None]],
    ) -> tuple[UUID, int, tuple[PlacementLink, ...]]: ...


@dataclass(frozen=True, slots=True)
class AgentPeerCalls:
    writes: OwnerLocalWrites
    turns: OwnerTurnExecutor
    nonce: Callable[[], str]
    delivery: AgentMessageDelivery | None = None
    exchange: PeerMessageExchange | None = None
    remote_birth: RemoteBirthHandler | None = None
    on_remote_child: Callable[[UUID, int], None] | None = None

    async def call(
        self, source: UUID, target: UUID, request: OwnerAgentCall, authorize_source: _SourceClaim
    ) -> OwnerAgentResult:
        if isinstance(request, InterruptAgent):
            return await self._interrupt(source, target, request, authorize_source)
        if isinstance(request, ReadAgentStatus):
            reply = await self._call(source, target, Snapshot(), authorize_source)
            if not isinstance(reply, TurnSnapshot):
                raise PeerContractError("peer Agent status did not return a snapshot")
            return AgentStatusRead(
                status="idling" if reply.selection.inbox_id is None else "running"
            )
        reply = await self._call(source, target, LastMessage(), authorize_source)
        if not isinstance(reply, LastMessageResult):
            raise PeerContractError("peer Agent did not return its last message")
        return AgentLastMessageRead(text=reply.text)

    async def _interrupt(
        self, source: UUID, target: UUID, request: InterruptAgent, authorize_source: _SourceClaim
    ) -> AgentInterruptResult:
        key = OperationKey(request.operation_key or self.nonce()).value

        def intent(selection: Selection | None = None) -> Selection | None:
            with self.writes.local_turn_transaction(source, write=selection is not None) as (
                conn,
                state,
            ):
                if not state.writable:
                    raise NotCurrentOwnerError("Agent interruption requires its active source")
                authorize_source(conn, state.placement.generation)
                return interrupt_intent(conn, key, target, request.message, selection=selection)

        selected = await asyncio.to_thread(intent)
        if selected is None:
            snapshot = await self._call(source, target, Snapshot(), authorize_source)
            if not isinstance(snapshot, TurnSnapshot):
                raise PeerContractError("Agent interruption requires a current turn snapshot")
            selected = await asyncio.to_thread(intent, snapshot.selection)
            if selected is None:
                raise RuntimeError("Agent interruption did not retain its selected turn")
        reply = await self._call(
            source,
            target,
            Interrupt(selection=selected, operation_key=key, message=request.message),
            authorize_source,
        )
        if not isinstance(reply, InterruptResult):
            raise PeerContractError("peer Agent did not return its interruption result")
        return AgentInterruptResult(interrupted=reply.interrupted)

    async def _call(
        self, source: UUID, target: UUID, operation: _Request, authorize_source: _SourceClaim
    ) -> _Reply:
        def prepare() -> tuple[str, AgentCall, AgentMessagePacket | None]:
            trust, placement, _ = self.writes.read_route_snapshot(target)
            node = placement.owner_node
            if node is None:
                raise NotCurrentOwnerError("Agent operation requires a known target owner")
            query = AgentCall(
                target=target,
                generation=placement.generation,
                nonce=self.nonce(),
                operation=operation,
            )
            local = self.writes.node.local_node
            _, origin, chain = self.writes.read_route_snapshot(source)
            with self.writes.local_turn_transaction(source, write=False) as (conn, state):
                if not state.writable or state.placement != origin:
                    raise NotCurrentOwnerError("Agent operation source placement changed")
                authorize_source(conn, origin.generation)
                if node == local:
                    return node, query, None
                delivery = self.delivery
                if delivery is None:
                    raise NotCurrentOwnerError("Agent operation has no enrolled peer signer")
                packet = signed_message_packet(
                    delivery.sign,
                    AgentMessageScope(trust.cluster_id, local, node, source, origin.generation),
                    action=AGENT_CALL,
                    body=query.model_dump_json().encode(),
                    placement=chain,
                )
                return node, query, packet

        node, query, packet = await asyncio.to_thread(prepare)
        principal = OriginPrincipal(f"agent:{source}")
        if packet is None:
            return await self._execute(query, principal, self._target_scope(query, principal))
        if self.exchange is None:
            raise ConnectionError("Agent operation has no configured peer route")
        reply = await self.exchange(packet)
        trust, current, _ = await asyncio.to_thread(self.writes.read_route_snapshot, target)
        if (
            (current.owner_node, current.generation) != (node, query.generation)
            or (reply.envelope.agent, reply.envelope.sender_node, reply.envelope.generation)
            != (target, node, query.generation)
            or reply.placement
        ):
            raise PeerContractError("Agent operation reply uses a different target placement")
        _ = authenticate_peer(
            trust,
            reply.envelope,
            audience_node=self.writes.node.local_node,
            action=AGENT_CALL_REPLY,
            body=reply.body,
        )
        verified = AgentCallReply.model_validate_json(reply.body)
        if verified.attempt != packet.attempt_digest:
            raise PeerContractError("Agent operation reply belongs to a different request")
        return verified.value

    async def spawn_remote(
        self,
        source: UUID,
        source_alias: int | None,
        target_node: str,
        request: SpawnAgent,
        authorize_source: _SourceClaim,
    ) -> int:
        op_key = OperationKey(request.operation_key or self.nonce()).value
        local = self.writes.node.local_node
        if target_node == local:
            raise ValueError("Remote spawn requires a distinct target node")

        def prepare() -> AgentMessagePacket:
            delivery = self.delivery
            if delivery is None:
                raise NotCurrentOwnerError("Remote spawn has no enrolled peer signer")
            trust, origin, chain = self.writes.read_route_snapshot(source)
            _ = trust.require_active(target_node)
            with self.writes.local_turn_transaction(source, write=False) as (conn, state):
                if not state.writable or state.placement != origin:
                    raise NotCurrentOwnerError("Remote spawn source placement changed")
                authorize_source(conn, origin.generation)
                body = (
                    RemoteSpawnCall(
                        nonce=self.nonce(),
                        operation_key=op_key,
                        parent_alias=source_alias,
                        prompt=request.prompt,
                        label=request.label,
                        harness=request.harness,
                        model=request.model,
                        reasoning_effort=request.reasoning_effort,
                        display_to_user=request.display_to_user,
                    )
                    .model_dump_json()
                    .encode()
                )
                return signed_message_packet(
                    delivery.sign,
                    AgentMessageScope(
                        trust.cluster_id, local, target_node, source, origin.generation
                    ),
                    action=AGENT_SPAWN,
                    body=body,
                    placement=chain,
                )

        packet = await asyncio.to_thread(prepare)
        if self.exchange is None:
            raise ConnectionError("Remote spawn has no configured peer route")
        try:
            reply = await self.exchange(packet)
        except PeerHTTPStatusError as exc:
            if exc.status == 409:
                raise OperationKeyConflictError("Remote spawn operation key conflict") from exc
            if exc.status == 403:
                raise PrincipalNotAuthorizedError("Remote spawn refused by target node") from exc
            if exc.status == 422:
                raise ValueError("Remote spawn request refused by target node") from exc
            raise

        def verify_and_record() -> int:
            trust = self.writes.read_membership_snapshot()
            if (
                reply.envelope.sender_node != target_node
                or reply.envelope.generation != 0
                or not reply.placement
            ):
                raise PeerContractError("Remote spawn reply has an invalid child placement")
            _ = authenticate_peer(
                trust,
                reply.envelope,
                audience_node=local,
                action=AGENT_SPAWN_REPLY,
                body=reply.body,
            )
            verified = RemoteSpawnReply.model_validate_json(reply.body)
            if verified.attempt != packet.attempt_digest or verified.agent != reply.envelope.agent:
                raise PeerContractError("Remote spawn reply does not match the request")
            held = _known_placement(self.writes, verified.agent)
            offered = verify_placement_chain(trust, held=held, chain=reply.placement)
            if reply.placement[0].kind is not LinkKind.BIRTH or (
                offered.owner_node,
                offered.generation,
            ) != (target_node, 0):
                raise PeerContractError("Remote spawn reply does not prove a valid child birth")
            _observe_placement(self.writes, verified.agent, reply.placement)
            if self.on_remote_child is not None:
                self.on_remote_child(verified.agent, verified.alias)
            return verified.alias

        return await asyncio.to_thread(verify_and_record)

    def peer_handler(self) -> tuple[frozenset[str], PeerMessageExchange]:
        return frozenset({AGENT_CALL, AGENT_SPAWN}), self.receive

    async def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        if packet.envelope.action == AGENT_SPAWN:
            return await self.receive_spawn(packet)
        delivery = self.delivery
        if delivery is None:
            raise NotCurrentOwnerError("Agent operation has no enrolled peer receiver")
        query = AgentCall.model_validate_json(packet.body)
        principal = OriginPrincipal(f"agent:{packet.envelope.agent}")
        target_scope = self._target_scope(query, principal)

        def authorize(trust: ClusterTrust, state: AuthorityState) -> None:
            target_scope(trust, state)
            delivery.authenticate_origin_at_gate(
                trust, packet, principal, query.target, action=AGENT_CALL
            )

        result = await self._execute(query, principal, authorize)
        return signed_message_packet(
            delivery.sign,
            AgentMessageScope(
                packet.envelope.cluster_id,
                self.writes.node.local_node,
                packet.envelope.sender_node,
                query.target,
                query.generation,
            ),
            action=AGENT_CALL_REPLY,
            body=AgentCallReply(attempt=packet.attempt_digest, value=result)
            .model_dump_json()
            .encode(),
        )

    async def receive_spawn(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        delivery, remote_birth = self.delivery, self.remote_birth
        if delivery is None or remote_birth is None:
            raise NotCurrentOwnerError("Remote spawn is unavailable on this node")
        local = self.writes.node.local_node
        if packet.envelope.sender_node == local:
            raise PeerContractError("Remote spawn must originate from another node")
        call = RemoteSpawnCall.model_validate_json(packet.body)

        def authenticate_parent() -> UUID:
            trust = self.writes.read_membership_snapshot()
            _ = authenticate_peer(
                trust,
                packet.envelope,
                audience_node=local,
                action=AGENT_SPAWN,
                body=packet.body,
            )
            parent = parse_agent_uuid(packet.envelope.agent)
            held = _known_placement(self.writes, parent)
            offered = verify_placement_chain(trust, held=held, chain=packet.placement)
            if offered.generation < held.generation or (
                offered.generation,
                offered.owner_node,
            ) != (packet.envelope.generation, packet.envelope.sender_node):
                raise PeerContractError("Signed remote parent does not hold the current generation")
            if offered.generation > held.generation:
                _observe_placement(self.writes, parent, packet.placement)
            return parent

        parent = await asyncio.to_thread(authenticate_parent)
        spawn_request = SpawnAgent(
            operation_key=call.operation_key,
            prompt=call.prompt,
            label=call.label,
            harness=call.harness,
            model=call.model,
            reasoning_effort=call.reasoning_effort,
            machine=local,
            display_to_user=call.display_to_user,
        )
        child_agent, child_alias, child_chain = await remote_birth(
            parent, call.parent_alias, spawn_request, nullcontext
        )
        return signed_message_packet(
            delivery.sign,
            AgentMessageScope(
                packet.envelope.cluster_id,
                local,
                packet.envelope.sender_node,
                child_agent,
                0,
            ),
            action=AGENT_SPAWN_REPLY,
            body=RemoteSpawnReply(
                attempt=packet.attempt_digest, agent=child_agent, alias=child_alias
            )
            .model_dump_json()
            .encode(),
            placement=child_chain,
        )

    def _target_scope(self, query: AgentCall, principal: OriginPrincipal) -> OwnerScopeCheck:
        def authorize(_trust: ClusterTrust, state: AuthorityState) -> None:
            if not state.writable or state.placement.generation != query.generation:
                raise NotCurrentOwnerError("Agent operation target placement is unavailable")
            if not self.writes.admit_inbound(principal, query.target):
                raise PrincipalNotAuthorizedError(principal.value)

        return authorize

    async def _execute(
        self, query: AgentCall, principal: OriginPrincipal, authorize: OwnerScopeCheck
    ) -> _Reply:
        operation = query.operation
        if isinstance(operation, Snapshot):
            return await asyncio.to_thread(self._snapshot, query.target, authorize)
        if isinstance(operation, LastMessage):
            text = await self.turns.read_latest_reply(query.target, authorize=authorize)
            return LastMessageResult(text=text)
        key = sha256(operation.operation_key.encode()).hexdigest()
        request = InboundRequest(
            query.target,
            query.generation,
            principal,
            OperationKey(f"peer-interrupt:{key}"),
            "chat",
            operation.message,
        )
        selected = (
            operation.selection.inbox_id
            if operation.selection.generation == query.generation
            else None
        )
        interrupted, record = await asyncio.to_thread(
            self.turns.interrupt_with_reason, request, selected=selected, authorize=authorize
        )
        if record is not None:
            self.turns.signal_cancel(query.target, record)
        return InterruptResult(interrupted=interrupted)

    def _snapshot(self, target: UUID, authorize: OwnerScopeCheck) -> TurnSnapshot:
        with self.writes.local_turn_transaction(target, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            turn = latest_turn(conn) if has_turn_schema(conn) else None
            inbox_id = None
            if turn is not None and turn.status is OwnerTurnStatus.RUNNING:
                if turn.generation != state.placement.generation:
                    raise NotCurrentOwnerError("Agent running claim belongs to another placement")
                inbox_id = turn.inbox_id
            selection = Selection(generation=state.placement.generation, inbox_id=inbox_id)
            return TurnSnapshot(selection=selection)


def _known_placement(writes: OwnerLocalWrites, agent: UUID) -> PlacementPrefix:
    try:
        placement, _ = writes.read_route_evidence(agent)
    except NotCurrentOwnerError:
        return PlacementPrefix(writes.node.membership.cluster_id, agent)
    return placement


def _observe_placement(
    writes: OwnerLocalWrites, agent: UUID, chain: tuple[PlacementLink, ...]
) -> None:
    (writes.node.agent_state_dir / str(agent)).mkdir(parents=True, exist_ok=True)
    writes.observe(agent, chain)
