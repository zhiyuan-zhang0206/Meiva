import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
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
from base.api_contracts.live_chat import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_run_status_from_attached,
)
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.db.sqlite.schemas.host import HOST_DB
from base.host.net.peer_exchange import NOT_HOME_STATUS, PeerHTTPStatusError, PeerNotHomeReply

from ...agent_message_delivery import AgentHome, AgentMessageDelivery, PeerMessageExchange
from ...agent_message_wire import AgentMessagePacket
from ...external.host_projection_reads import ProjectionReader
from ...host_local import HostLocalWrites, HostScopeCheck
from ...host_turn_types import HostTurnRecord
from .agent_call_wire import (
    AGENT_CALL,
    AGENT_CALL_NODE,
    AGENT_CALL_REPLY,
    AGENT_SPAWN,
    AGENT_SPAWN_NODE,
    AGENT_SPAWN_REPLY,
    AgentCall,
    AgentCallReply,
    Interrupt,
    InterruptResult,
    LastMessage,
    LastMessageResult,
    ReadStatus,
    RemoteSpawnCall,
    RemoteSpawnReply,
    Selection,
    Snapshot,
    StatusResult,
    TurnSnapshot,
)
from .agent_interrupt import (
    has_interrupt_intent_schema,
    install_interrupt_intent_schema,
    interrupt_intent,
)

type _Request = Snapshot | ReadStatus | LastMessage | Interrupt
type _Reply = TurnSnapshot | StatusResult | LastMessageResult | InterruptResult
type ReadAttachedStatus = Callable[[UUID, HostScopeCheck], Awaitable[AttachedRunStatus | None]]
type _SourceClaim = Callable[[Connection], None]
# Who calls: an Agent hosted here, or `NODE_CALLER`, this node for a caller that is no Agent
# (an external MCP client). A node call keeps its state in `host.db` and reaches the target as
# `external:mcp`, the principal the same call has when the target is hosted here.
type CallSource = UUID | None
NODE_CALLER: CallSource = None


def _no_claim(_conn: Connection) -> None:
    return None


class RemoteBirthHandler(Protocol):
    async def __call__(
        self,
        parent: UUID,
        parent_alias: int | None,
        request: SpawnAgent,
        scope: Callable[[], AbstractContextManager[None]],
    ) -> tuple[UUID, int]: ...


class ExternalBirthHandler(Protocol):
    async def __call__(self, request: SpawnAgent, *, spawner: UUID) -> tuple[int, UUID]: ...


class TurnCancelPort(Protocol):
    def running_inbox(self, agent: UUID) -> int | None: ...

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: int | None, authorize: HostScopeCheck
    ) -> tuple[bool, HostTurnRecord | None]: ...

    def signal_cancel(self, agent: UUID, record: HostTurnRecord) -> None: ...


@dataclass(frozen=True, slots=True)
class AgentPeerCalls:
    writes: HostLocalWrites
    turns: TurnCancelPort
    nonce: Callable[[], str]
    delivery: AgentMessageDelivery | None = None
    exchange: PeerMessageExchange | None = None
    remote_birth: RemoteBirthHandler | None = None
    external_birth: ExternalBirthHandler | None = None
    on_remote_child: Callable[[UUID, int], None] | None = None
    read_attached_status: ReadAttachedStatus = field(kw_only=True)
    projection: ProjectionReader | None = None

    async def call(
        self,
        source: CallSource,
        target: UUID,
        request: HostAgentCall,
        authorize_source: _SourceClaim = _no_claim,
    ) -> HostAgentResult:
        if isinstance(request, InterruptAgent):
            return await self._interrupt(source, target, request, authorize_source)
        if isinstance(request, ReadAgentStatus):
            reply = await self._call(source, target, ReadStatus(), authorize_source)
            if not isinstance(reply, StatusResult):
                raise PeerContractError("peer Agent status did not return a status result")
            return AgentStatusRead(status=reply.status)
        reply = await self._call(source, target, LastMessage(), authorize_source)
        if not isinstance(reply, LastMessageResult):
            raise PeerContractError("peer Agent did not return its last message")
        return AgentLastMessageRead(text=reply.text)

    async def _interrupt(
        self,
        source: CallSource,
        target: UUID,
        request: InterruptAgent,
        authorize_source: _SourceClaim,
    ) -> AgentInterruptResult:
        key = OperationKey(request.operation_key or self.nonce()).value

        def intent(selection: Selection | None = None) -> Selection | None:
            with self._source(source, authorize_source, write=selection is not None) as conn:
                if source is not None:
                    if selection is not None:
                        install_interrupt_intent_schema(conn)
                    elif not has_interrupt_intent_schema(conn):
                        return None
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

    @contextmanager
    def _source(
        self, source: CallSource, authorize_source: _SourceClaim, *, write: bool
    ) -> Generator[Connection]:
        """The caller's own database: its `agent.db`, or `host.db` for this node."""
        if source is None:
            node = self.writes.node
            transaction = (
                HOST_DB.write(node.host_db, darwin=node.darwin, timeout_s=node.timeout_s)
                if write
                else HOST_DB.read(node.host_db, timeout_s=node.timeout_s)
            )
            with node.commit_gate, transaction as conn:
                authorize_source(conn)
                yield conn
            return
        with self.writes.local_turn_transaction(source, write=write) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Agent operation requires its active source")
            authorize_source(conn)
            yield conn

    # meiva:note
    # A route can be stale: the directory remembered a node that is no longer the Agent's host,
    # which answers `not_home`. Nothing was applied there, so the caller refreshes the directory
    # once and asks again; a second `not_home` reaches the caller.
    async def _call(
        self, source: CallSource, target: UUID, operation: _Request, authorize_source: _SourceClaim
    ) -> _Reply:
        try:
            return await self._call_home(
                source, target, await self._home(target), operation, authorize_source
            )
        except NotHomeError:
            if self.delivery is None:
                raise
            home = await self.delivery.refresh_home(target)
            if home is None:
                raise
        return await self._call_home(source, target, home, operation, authorize_source)

    async def _call_home(
        self,
        source: CallSource,
        target: UUID,
        home: AgentHome,
        operation: _Request,
        authorize_source: _SourceClaim,
    ) -> _Reply:
        local = self.writes.node.local_node
        query = AgentCall(target=target, nonce=self.nonce(), operation=operation)

        def prepare() -> None:
            if source is not None:
                with self._source(source, authorize_source, write=False):
                    pass
            if home.node != local:
                self.writes.require_known_host(home.node)

        await asyncio.to_thread(prepare)
        principal = EXTERNAL_MCP_PRINCIPAL if source is None else OriginPrincipal(f"agent:{source}")
        if home.node == local:
            return await self._execute(query, principal, self._target_scope(query, principal))
        if self.exchange is None:
            raise ConnectionError("Agent operation has no configured peer route")
        packet = (
            AgentMessagePacket(
                local, home.node, target, AGENT_CALL_NODE, query.model_dump_json().encode()
            )
            if source is None
            else AgentMessagePacket(
                local, home.node, source, AGENT_CALL, query.model_dump_json().encode()
            )
        )
        try:
            reply = await self.exchange(packet)
        except PeerHTTPStatusError as exc:
            self._forget(target)
            if exc.status == NOT_HOME_STATUS:
                try:
                    not_home = PeerNotHomeReply.model_validate_json(exc.body)
                except ValueError as error:
                    raise PeerContractError(
                        "Agent operation not_home reply has no valid body"
                    ) from error
                raise NotHomeError(target, not_home.host_node) from exc
            raise
        except ConnectionError:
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
            route = self.writes.read_route_snapshot(target)
        except NotCurrentHostError:
            return None
        local = self.writes.node.local_node
        return AgentHome(local) if route.host_node == local else None

    def _forget(self, target: UUID) -> None:
        if self.delivery is not None:
            self.delivery.forget_home(target)

    async def spawn_remote(
        self,
        source: UUID,
        source_alias: int | None,
        target_host: str,
        request: SpawnAgent,
        authorize_source: _SourceClaim,
    ) -> int:
        """Spawn a child of `source` on another member."""
        return await self._spawn(source, source_alias, target_host, request, authorize_source)

    async def spawn_remote_external(
        self, spawner: UUID, target_host: str, request: SpawnAgent
    ) -> int:
        """Spawn an Agent on another member for the external MCP identity `spawner`."""
        return await self._spawn(None, None, target_host, request, _no_claim, spawner=spawner)

    async def _spawn(
        self,
        source: CallSource,
        source_alias: int | None,
        target_node: str,
        request: SpawnAgent,
        authorize_source: _SourceClaim,
        *,
        spawner: UUID | None = None,
    ) -> int:
        local = self.writes.node.local_node
        if target_node == local:
            raise ValueError("Remote spawn requires a distinct target node")

        def prepare() -> AgentMessagePacket:
            self.writes.require_known_host(target_node)
            if source is not None:
                with self._source(source, authorize_source, write=False):
                    pass
            body = RemoteSpawnCall(
                nonce=self.nonce(),
                parent_alias=source_alias,
                prompt=request.prompt,
                label=request.label,
                harness=request.harness,
                model=request.model,
                reasoning_effort=request.reasoning_effort,
                display_to_user=request.display_to_user,
            )
            if source is None:
                if spawner is None:
                    raise ValueError("A node spawn names its external spawner")
                return AgentMessagePacket(
                    local, target_node, spawner, AGENT_SPAWN_NODE, body.model_dump_json().encode()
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
        return frozenset({AGENT_CALL, AGENT_CALL_NODE, AGENT_SPAWN, AGENT_SPAWN_NODE}), self.receive

    async def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Serve one call from another member; the peer route has admitted the sender."""
        if packet.action in {AGENT_SPAWN, AGENT_SPAWN_NODE}:
            return await self.receive_spawn(packet)
        query = AgentCall.model_validate_json(packet.body)
        if packet.action == AGENT_CALL_NODE:
            # A call of the sending node itself; it names the target as `agent`.
            if packet.agent != query.target:
                raise PeerContractError("node call packet names another target")
            principal = EXTERNAL_MCP_PRINCIPAL
        else:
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
        local = self.writes.node.local_node
        if packet.sender == local:
            raise PeerContractError("Remote spawn must originate from another node")
        call = RemoteSpawnCall.model_validate_json(packet.body)
        spawn_request = SpawnAgent(
            prompt=call.prompt,
            label=call.label,
            harness=call.harness,
            model=call.model,
            reasoning_effort=call.reasoning_effort,
            machine=local,
            display_to_user=call.display_to_user,
        )
        child_agent, child_alias = await self._birth(packet, call, spawn_request)
        body = RemoteSpawnReply(attempt=packet.attempt_digest, agent=child_agent, alias=child_alias)
        return AgentMessagePacket(
            local, packet.sender, child_agent, AGENT_SPAWN_REPLY, body.model_dump_json().encode()
        )

    async def _birth(
        self, packet: AgentMessagePacket, call: RemoteSpawnCall, request: SpawnAgent
    ) -> tuple[UUID, int]:
        if packet.action == AGENT_SPAWN_NODE:
            external_birth = self.external_birth
            if external_birth is None:
                raise NotCurrentHostError("Remote spawn is unavailable on this node")
            alias, agent = await external_birth(request, spawner=packet.agent)
            return agent, alias
        remote_birth = self.remote_birth
        if remote_birth is None:
            raise NotCurrentHostError("Remote spawn is unavailable on this node")
        return await remote_birth(
            parse_agent_uuid(packet.agent), call.parent_alias, request, nullcontext
        )

    def _target_scope(self, query: AgentCall, principal: OriginPrincipal) -> HostScopeCheck:
        def authorize(state: AuthorityState) -> None:
            if not state.writable:
                raise NotCurrentHostError("Agent operation target is not writable on this host")
            if not self.writes.admit_inbound(principal, query.target):
                raise PrincipalNotAuthorizedError(principal.value)

        return authorize

    async def _execute(
        self, query: AgentCall, principal: OriginPrincipal, authorize: HostScopeCheck
    ) -> _Reply:
        operation = query.operation
        if isinstance(operation, Snapshot):
            return await asyncio.to_thread(self._snapshot, query.target, authorize)
        if isinstance(operation, ReadStatus):
            return await self._read_target_status(query.target, authorize)
        if isinstance(operation, LastMessage):
            if self.projection is None:
                raise RuntimeError("Agent peer last message requires the Host projection reader")
            text = await self.projection.read_latest_reply(query.target, authorize=authorize)
            return LastMessageResult(text=text)
        key = sha256(operation.operation_key.encode()).hexdigest()
        request = InboundRequest(
            query.target,
            principal,
            OperationKey(f"peer-interrupt:{key}"),
            "chat",
            operation.message,
        )
        interrupted, record = await asyncio.to_thread(
            self.turns.interrupt_with_reason,
            request,
            selected=operation.selection.inbox_id,
            authorize=authorize,
        )
        if record is not None:
            self.turns.signal_cancel(query.target, record)
        return InterruptResult(interrupted=interrupted)

    async def _read_target_status(self, target: UUID, authorize: HostScopeCheck) -> StatusResult:
        attached = await self.read_attached_status(target, authorize)
        if attached is not None:
            return StatusResult(status=agent_run_status_from_attached(attached))
        status: AgentRunStatus = await asyncio.to_thread(self._turn_status, target, authorize)
        return StatusResult(status=status)

    def _turn_status(self, target: UUID, authorize: HostScopeCheck) -> AgentRunStatus:
        selection = self._snapshot(target, authorize).selection
        return "running" if selection.inbox_id is not None else "idling"

    def _snapshot(self, target: UUID, authorize: HostScopeCheck) -> TurnSnapshot:
        with self.writes.local_turn_transaction(target, write=False, authorize=authorize) as (
            _conn,
            _,
        ):
            pass
        return TurnSnapshot(selection=Selection(inbox_id=self.turns.running_inbox(target)))
