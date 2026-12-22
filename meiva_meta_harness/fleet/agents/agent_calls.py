import asyncio
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.api_contracts.identity import parse_agent_uuid
from meiva.support.host_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    InterruptAgent,
    ReadAgentStatus,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    PeerMessageExchange,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
    InterruptResult,
    LastMessage,
    LastMessageResult,
    ReadStatus,
    Snapshot,
    StatusResult,
    TurnSnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    AgentOperation,
    AgentOperationResult,
    LocalAgentCalls,
    ReadAttachedStatus,
    ReadLiveness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    CallSource,
    TurnCancelPort,
)
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.fleet.agents.agent_call_wire import (
    AGENT_CALL,
    AGENT_CALL_NODE,
    AGENT_CALL_REPLY,
    AGENT_SPAWN,
    AGENT_SPAWN_NODE,
    AGENT_SPAWN_REPLY,
    AgentCall,
    AgentCallReply,
    RemoteSpawnCall,
    RemoteSpawnReply,
)
from meiva_meta_harness.host.net.peer_exchange import (
    NOT_HOME_STATUS,
    PeerHTTPStatusError,
    PeerNotHomeReply,
)

type _SourceClaim = Callable[[Connection], None]


def _no_claim(_conn: Connection) -> None:
    return None


class RemoteBirthHandler(Protocol):
    async def __call__(
        self,
        parent: UUID,
        request: SpawnAgent,
        scope: Callable[[], AbstractContextManager[None]],
    ) -> tuple[UUID, int]: ...


class ExternalBirthHandler(Protocol):
    async def __call__(self, request: SpawnAgent, *, spawner: UUID) -> tuple[int, UUID]: ...


@dataclass(frozen=True, slots=True)
class AgentPeerCalls:
    writes: HostLocalWrites
    turns: TurnCancelPort
    nonce: Callable[[], str]
    delivery: AgentMessageDelivery | None = None
    exchange: PeerMessageExchange | None = None
    remote_birth: RemoteBirthHandler | None = None
    external_birth: ExternalBirthHandler | None = None
    learn_number: Callable[[UUID, int], None] = field(kw_only=True)
    read_attached_status: ReadAttachedStatus = field(kw_only=True)
    read_liveness: ReadLiveness | None = field(default=None, kw_only=True)
    last_contact: Callable[[UUID], datetime | None] | None = field(default=None, kw_only=True)
    projection: ProjectionReader | None = None

    local: LocalAgentCalls = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "local",
            LocalAgentCalls(
                self.writes,
                self.turns,
                self.read_attached_status,
                self.projection,
                self.read_liveness,
                self.last_contact,
            ),
        )

    async def call(
        self,
        source: CallSource,
        target: UUID,
        request: HostAgentCall,
        authorize_source: _SourceClaim = _no_claim,
    ) -> HostAgentResult:
        if isinstance(request, InterruptAgent):
            reply = await self.interrupt_target(
                source, target, request.message, request.operation_key, authorize_source
            )
            return AgentInterruptResult(interrupted=reply.interrupted)
        if isinstance(request, ReadAgentStatus):
            reply = await self._call(source, target, ReadStatus(), authorize_source)
            if not isinstance(reply, StatusResult):
                raise PeerContractError("peer Agent status did not return a status result")
            return AgentStatusRead(
                status=reply.status,
                working=reply.working,
                active=reply.active,
                liveness=reply.liveness,
                last_seen_at=reply.last_seen_at,
                unavailable_hosts=reply.unavailable_hosts,
            )
        reply = await self._call(source, target, LastMessage(), authorize_source)
        if not isinstance(reply, LastMessageResult):
            raise PeerContractError("peer Agent did not return its last message")
        return AgentLastMessageRead(text=reply.text)

    async def interrupt_target(
        self,
        source: CallSource,
        target: UUID,
        message: str | None,
        operation_key: str | None,
        authorize_source: _SourceClaim = _no_claim,
    ) -> InterruptResult:
        key = OperationKey(operation_key or self.nonce()).value
        snapshot = await self._call(source, target, Snapshot(), authorize_source)
        if not isinstance(snapshot, TurnSnapshot):
            raise PeerContractError("Agent interruption requires a current turn snapshot")
        reply = await self._call(
            source,
            target,
            Interrupt(turn_id=snapshot.turn_id, operation_key=key, message=message),
            authorize_source,
        )
        if not isinstance(reply, InterruptResult):
            raise PeerContractError("peer Agent did not return its interruption result")
        return reply

    @contextmanager
    def _source(self, source: UUID, authorize_source: _SourceClaim) -> Generator[Connection]:
        with self.writes.local_turn_transaction(source, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Agent operation requires its active source")
            authorize_source(conn)
            yield conn

    # meiva:note
    # A route can be stale: the directory remembered a node that is no longer the Agent's host,
    # which answers `not_home`. Nothing was applied there, so the caller refreshes the directory
    # once and asks again; a second `not_home` reaches the caller.
    async def _call(
        self,
        source: CallSource,
        target: UUID,
        operation: AgentOperation,
        authorize_source: _SourceClaim,
    ) -> AgentOperationResult:
        try:
            return await self._call_home(
                source, target, await self._home(target), operation, authorize_source
            )
        except NotHomeError:
            if self.delivery is None:
                raise
            home = await self.delivery.home_of(target)
            if home is None:
                raise
        return await self._call_home(source, target, home, operation, authorize_source)

    async def _call_home(
        self,
        source: CallSource,
        target: UUID,
        home: AgentHome,
        operation: AgentOperation,
        authorize_source: _SourceClaim,
    ) -> AgentOperationResult:
        local = self.writes.node.local_node
        query = AgentCall(target=target, nonce=self.nonce(), operation=operation)

        def prepare() -> None:
            if source is not None:
                with self._source(source, authorize_source):
                    pass
            if home.node != local:
                self.writes.require_known_host(home.node)

        await asyncio.to_thread(prepare)
        principal = EXTERNAL_MCP_PRINCIPAL if source is None else OriginPrincipal(f"agent:{source}")
        if home.node == local:
            return await self.local.execute(query.target, query.operation, principal)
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
            if exc.status == 409 and isinstance(operation, Interrupt):
                raise OperationKeyConflictError(
                    "Agent interruption operation key identifies another reason"
                ) from exc
            if exc.status == NOT_HOME_STATUS:
                try:
                    not_home = PeerNotHomeReply.model_validate_json(exc.body)
                except ValueError as error:
                    raise PeerContractError(
                        "Agent operation not_home reply has no valid body"
                    ) from error
                raise NotHomeError(target, not_home.host) from exc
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

    async def spawn_remote(
        self,
        source: UUID,
        source_alias: int | None,
        target_host: str,
        request: SpawnAgent,
        authorize_source: _SourceClaim,
    ) -> int:
        """Spawn a child of `source` on another member; return its number."""
        alias, _ = await self._spawn(source, source_alias, target_host, request, authorize_source)
        return alias

    async def spawn_remote_external(
        self, spawner: UUID, target_host: str, request: SpawnAgent
    ) -> tuple[int, UUID]:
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
    ) -> tuple[int, UUID]:
        local = self.writes.node.local_node
        if target_node == local:
            raise ValueError("Remote spawn requires a distinct target node")

        def prepare() -> AgentMessagePacket:
            self.writes.require_known_host(target_node)
            if source is not None:
                with self._source(source, authorize_source):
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
        await asyncio.to_thread(self.learn_number, verified.agent, verified.alias)
        return verified.alias, verified.agent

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
        result = await self.local.execute(query.target, query.operation, principal)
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
        parent = parse_agent_uuid(packet.agent)
        if call.parent_alias is not None:
            await asyncio.to_thread(self.learn_number, parent, call.parent_alias)
        return await remote_birth(parent, request, nullcontext)
