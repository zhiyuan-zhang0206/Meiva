import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.host_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    InterruptAgent,
    ReadAgentStatus,
    SpawnAgent,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError
from base.host.net.peer_exchange import PeerHTTPStatusError

from ...agent_message_delivery import AgentHome, AgentMessageDelivery, PeerMessageExchange
from ...agent_message_wire import AgentMessagePacket
from ...host_local import HostLocalWrites
from ...host_turn import HostTurnExecutor
from ...host_turn_store import has_turn_schema, latest_turn
from ...host_turn_types import HostScopeCheck, HostTurnStatus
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
    ) -> tuple[UUID, int]: ...


@dataclass(frozen=True, slots=True)
class AgentPeerCalls:
    writes: HostLocalWrites
    turns: HostTurnExecutor
    nonce: Callable[[], str]
    delivery: AgentMessageDelivery | None = None
    exchange: PeerMessageExchange | None = None
    remote_birth: RemoteBirthHandler | None = None
    on_remote_child: Callable[[UUID, int], None] | None = None

    async def call(
        self, source: UUID, target: UUID, request: HostAgentCall, authorize_source: _SourceClaim
    ) -> HostAgentResult:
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
                    raise NotCurrentHostError("Agent interruption requires its active source")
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
        home = await self._home(target)
        local = self.writes.node.local_node
        query = AgentCall(
            target=target, generation=home.generation, nonce=self.nonce(), operation=operation
        )

        def prepare() -> None:
            with self.writes.local_turn_transaction(source, write=False) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Agent operation requires its active source")
                authorize_source(conn, state.placement.generation)
                if home.node != local:
                    _ = self.writes.read_membership_snapshot().require_active(home.node)

        await asyncio.to_thread(prepare)
        principal = OriginPrincipal(f"agent:{source}")
        if home.node == local:
            return await self._execute(query, principal, self._target_scope(query, principal))
        if self.exchange is None:
            raise ConnectionError("Agent operation has no configured peer route")
        packet = AgentMessagePacket(
            local, home.node, source, AGENT_CALL, query.model_dump_json().encode()
        )
        try:
            reply = await self.exchange(packet)
        except (ConnectionError, PeerHTTPStatusError):
            self._forget(target)
            raise
        if (reply.action, reply.sender, reply.audience, reply.agent) != (
            AGENT_CALL_REPLY,
            home.node,
            local,
            target,
        ):
            raise PeerContractError("Agent operation reply is from a different target or node")
        verified = AgentCallReply.model_validate_json(reply.body)
        if verified.attempt != packet.attempt_digest:
            raise PeerContractError("Agent operation reply belongs to a different request")
        return verified.value

    async def _home(self, target: UUID) -> AgentHome:
        delivery = self.delivery
        home = (
            await asyncio.to_thread(self._local_home, target)
            if delivery is None
            else await delivery.home_of(target)
        )
        if home is None:
            raise NotCurrentHostError("Agent operation requires a known target host")
        return home

    def _local_home(self, target: UUID) -> AgentHome | None:
        try:
            _, placement, _ = self.writes.read_route_snapshot(target)
        except NotCurrentHostError:
            return None
        local = self.writes.node.local_node
        return AgentHome(local, placement.generation) if placement.host_node == local else None

    def _forget(self, target: UUID) -> None:
        if self.delivery is not None:
            self.delivery.forget_home(target)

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
            _ = self.writes.read_membership_snapshot().require_active(target_node)
            with self.writes.local_turn_transaction(source, write=False) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Remote spawn requires its active source")
                authorize_source(conn, state.placement.generation)
            body = RemoteSpawnCall(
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
            return AgentMessagePacket(
                local, target_node, source, AGENT_SPAWN, body.model_dump_json().encode()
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
        if (reply.action, reply.sender, reply.audience) != (AGENT_SPAWN_REPLY, target_node, local):
            raise PeerContractError("Remote spawn reply is from a different node")
        verified = RemoteSpawnReply.model_validate_json(reply.body)
        if verified.attempt != packet.attempt_digest or verified.agent != reply.agent:
            raise PeerContractError("Remote spawn reply does not match the request")
        if self.on_remote_child is not None:
            self.on_remote_child(verified.agent, verified.alias)
        return verified.alias

    def peer_handler(self) -> tuple[frozenset[str], PeerMessageExchange]:
        return frozenset({AGENT_CALL, AGENT_SPAWN}), self.receive

    async def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Serve one call from another member; the peer route has admitted the sender."""
        if packet.action == AGENT_SPAWN:
            return await self.receive_spawn(packet)
        query = AgentCall.model_validate_json(packet.body)
        principal = OriginPrincipal(f"agent:{packet.agent}")
        result = await self._execute(query, principal, self._target_scope(query, principal))
        return AgentMessagePacket(
            self.writes.node.local_node,
            packet.sender,
            query.target,
            AGENT_CALL_REPLY,
            AgentCallReply(attempt=packet.attempt_digest, value=result).model_dump_json().encode(),
        )

    async def receive_spawn(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        remote_birth = self.remote_birth
        if remote_birth is None:
            raise NotCurrentHostError("Remote spawn is unavailable on this node")
        local = self.writes.node.local_node
        if packet.sender == local:
            raise PeerContractError("Remote spawn must originate from another node")
        call = RemoteSpawnCall.model_validate_json(packet.body)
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
        child_agent, child_alias = await remote_birth(
            parse_agent_uuid(packet.agent), call.parent_alias, spawn_request, nullcontext
        )
        body = RemoteSpawnReply(attempt=packet.attempt_digest, agent=child_agent, alias=child_alias)
        return AgentMessagePacket(
            local, packet.sender, child_agent, AGENT_SPAWN_REPLY, body.model_dump_json().encode()
        )

    def _target_scope(self, query: AgentCall, principal: OriginPrincipal) -> HostScopeCheck:
        def authorize(_trust: ClusterTrust, state: AuthorityState) -> None:
            if not state.writable or state.placement.generation != query.generation:
                raise NotCurrentHostError("Agent operation target placement is unavailable")
            if not self.writes.admit_inbound(principal, query.target):
                raise PrincipalNotAuthorizedError(principal.value)

        return authorize

    async def _execute(
        self, query: AgentCall, principal: OriginPrincipal, authorize: HostScopeCheck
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

    def _snapshot(self, target: UUID, authorize: HostScopeCheck) -> TurnSnapshot:
        with self.writes.local_turn_transaction(target, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            turn = latest_turn(conn) if has_turn_schema(conn) else None
            inbox_id = None
            if turn is not None and turn.status is HostTurnStatus.RUNNING:
                if turn.generation != state.placement.generation:
                    raise NotCurrentHostError("Agent running claim belongs to another placement")
                inbox_id = turn.inbox_id
            selection = Selection(generation=state.placement.generation, inbox_id=inbox_id)
            return TurnSnapshot(selection=selection)
