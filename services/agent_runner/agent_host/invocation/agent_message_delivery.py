# meiva:link services/agent_runner/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    DeliveryReceipt,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    request_digest,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.placement import (
    PlacementPrefix,
    accept_redirect,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    authenticate_peer,
)
from base.db.sqlite.write import read_transaction, write_transaction

from .agent_message_outbox import (
    AgentMessage,
    QueuedAgentMessage,
    enqueue_message,
    has_pending_messages,
    install_outbox,
    pending_batch,
    settle_message,
)
from .agent_message_wire import (
    INBOX_ACCEPT,
    INBOX_ACK,
    INBOX_REDIRECT,
    MAX_AGENT_MESSAGE_BODY_BYTES,
    AckBody,
    AgentMessagePacket,
    AgentMessageScope,
    PeerInbound,
    redirect_body,
    signed_message_packet,
)
from .owner_local import OwnerLocalWrites

PeerMessageExchange = Callable[[AgentMessagePacket], Awaitable[AgentMessagePacket]]

_RETRYABLE = (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    PrincipalNotAuthorizedError,
    OperationKeyConflictError,
    PeerContractError,
    ConnectionError,
)


@dataclass(frozen=True, slots=True)
class AgentMessageBatch:
    attempted: int
    settled: int


@dataclass(frozen=True, slots=True)
class AgentMessageDelivery:
    writes: OwnerLocalWrites
    sign: Callable[[bytes], bytes]
    wake_outbox: Callable[[UUID], None] | None = None

    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
        authorize_source: Callable[[Connection, int], None] | None = None,
    ) -> QueuedAgentMessage:
        message = AgentMessage(
            parse_agent_uuid(source),
            parse_agent_uuid(target),
            operation_key,
            kind,
            content,
            payload_json,
        )
        _ = message.as_peer_inbound(MAX_SEQ).body()
        with self._source_transaction(message.source) as (conn, _, authority):
            if authorize_source is not None:
                authorize_source(conn, authority.read(conn).placement.generation)
            queued = enqueue_message(conn, message)
        if self.wake_outbox is not None and queued.receipt is None:
            self.wake_outbox(queued.source)
        return queued

    async def dispatch_pending(
        self, source: UUID, exchange: PeerMessageExchange, *, limit: int = 32
    ) -> int:
        return (await self.dispatch_batch(source, exchange, limit=limit)).settled

    async def dispatch_batch(
        self, source: UUID, exchange: PeerMessageExchange, *, limit: int
    ) -> AgentMessageBatch:
        if type(limit) is not int or not 1 <= limit <= 256:
            raise ValueError("agent message dispatch limit must be between 1 and 256")
        try:
            messages = await asyncio.to_thread(self._pending, parse_agent_uuid(source), limit)
        except (AgentFrozenError, NotCurrentOwnerError):
            return AgentMessageBatch(0, 0)
        settled = 0
        for message in messages:
            try:
                attempt = await asyncio.to_thread(self._prepare, message)
                if attempt.envelope.audience_node == self.writes.node.local_node:
                    reply = await asyncio.to_thread(self.receive, attempt)
                else:
                    reply = await exchange(attempt)
                settled += await asyncio.to_thread(self._apply_reply, message, attempt, reply)
            except _RETRYABLE:
                continue
        return AgentMessageBatch(len(messages), settled)

    def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        if len(packet.body) > MAX_AGENT_MESSAGE_BODY_BYTES:
            raise PeerContractError("agent message exceeds the peer body limit")
        inbound = PeerInbound.model_validate_json(packet.body)
        origin = packet.envelope
        request = inbound.inbound(OriginPrincipal(f"agent:{parse_agent_uuid(origin.agent)}"))
        target = request.agent
        self.authenticate_origin(packet, request.principal, target, action=INBOX_ACCEPT)
        trust, route, chain = self.writes.read_route_snapshot(target)
        if route.generation > inbound.routed_generation:
            return signed_message_packet(
                self.sign,
                AgentMessageScope(
                    trust.cluster_id,
                    self.writes.node.local_node,
                    origin.sender_node,
                    target,
                    route.generation,
                ),
                action=INBOX_REDIRECT,
                body=redirect_body(packet, chain),
                placement=chain,
            )
        self._require_received_route(route, inbound.routed_generation)
        receipt = self.writes.accept_peer(target, origin, packet.body).receipt
        trust, route, _ = self.writes.read_route_snapshot(target)
        self._require_received_route(route, inbound.routed_generation)
        receipt_body = AckBody(
            attempt=packet.attempt_digest,
            digest=receipt.digest,
            receipt_generation=receipt.generation,
            inbox_id=receipt.inbox_id,
        ).body()
        return signed_message_packet(
            self.sign,
            AgentMessageScope(
                trust.cluster_id,
                self.writes.node.local_node,
                origin.sender_node,
                target,
                route.generation,
            ),
            action=INBOX_ACK,
            body=receipt_body,
        )

    def _pending(self, source: UUID, limit: int) -> list[AgentMessage]:
        with self._source_transaction(source, write=False) as (conn, _, _):
            if not has_pending_messages(conn):
                return []
        with self._source_transaction(source) as (conn, _, _):
            return pending_batch(conn, source, limit=limit)

    def _prepare(self, message: AgentMessage) -> AgentMessagePacket:
        with self._source_transaction(message.source) as (conn, trust, store):
            origin, chain = store.read_placement_evidence(conn)
            route = self._target_state(message, origin).placement
            target_node = route.owner_node
            if target_node is None:
                raise NotCurrentOwnerError("agent message has no verified target route")
            _ = trust.require_active(target_node)
            body = message.as_peer_inbound(route.generation).body()
        return signed_message_packet(
            self.sign,
            AgentMessageScope(
                trust.cluster_id,
                self.writes.node.local_node,
                target_node,
                message.source,
                origin.placement.generation,
            ),
            action=INBOX_ACCEPT,
            body=body,
            placement=chain,
        )

    def _apply_reply(
        self, message: AgentMessage, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> bool:
        response = reply.envelope
        if response.action == INBOX_REDIRECT:
            self._observe_redirect(message, attempt, reply)
            return False
        return self._settle_ack(message, attempt, reply)

    def _settle_ack(
        self, message: AgentMessage, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> bool:
        routed = PeerInbound.model_validate_json(attempt.body).routed_generation
        if reply.placement or reply.envelope.generation != routed:
            raise PeerContractError("agent message acknowledgement has an unexpected route")
        ack = AckBody.decode(reply.body)
        request = message.request()
        if (
            ack.attempt != attempt.attempt_digest
            or ack.digest != request_digest(request)
            or ack.receipt_generation > routed
        ):
            raise PeerContractError("agent message acknowledgement does not match the attempt")
        receipt = DeliveryReceipt(
            message.target,
            ack.receipt_generation,
            request.principal,
            request.operation_key,
            ack.digest,
            ack.inbox_id,
        )
        with self._source_transaction(message.source) as (conn, trust, store):
            self._authenticate_reply(trust, message, attempt, reply, action=INBOX_ACK)
            current = store.read(conn)
            route = self._target_state(message, current).placement
            if current.placement.generation != attempt.envelope.generation or (
                route.owner_node,
                route.generation,
            ) != (reply.envelope.sender_node, routed):
                raise PeerContractError("agent message acknowledgement uses a superseded placement")
            return settle_message(conn, message, receipt, ack_digest=reply.attempt_digest)

    def _authenticate_reply(
        self,
        trust: ClusterTrust,
        message: AgentMessage,
        attempt: AgentMessagePacket,
        reply: AgentMessagePacket,
        *,
        action: str,
    ) -> None:
        if (reply.envelope.agent, reply.envelope.sender_node) != (
            message.target,
            attempt.envelope.audience_node,
        ):
            raise PeerContractError("agent message reply is from a different target or node")
        _ = authenticate_peer(
            trust,
            reply.envelope,
            audience_node=self.writes.node.local_node,
            action=action,
            body=reply.body,
        )

    def authenticate_origin(
        self, packet: AgentMessagePacket, principal: OriginPrincipal, target: UUID, *, action: str
    ) -> None:
        with self.writes.node.commit_gate:
            self.authenticate_origin_at_gate(
                self._trust(), packet, principal, target, action=action
            )

    def authenticate_origin_at_gate(
        self,
        trust: ClusterTrust,
        packet: AgentMessagePacket,
        principal: OriginPrincipal,
        target: UUID,
        *,
        action: str,
    ) -> None:
        origin = packet.envelope
        _ = authenticate_peer(
            trust,
            origin,
            audience_node=self.writes.node.local_node,
            action=action,
            body=packet.body,
        )
        held = self._known_placement(origin.agent)
        offered = verify_placement_chain(trust, held=held, chain=packet.placement)
        if offered.generation < held.generation or (offered.generation, offered.owner_node) != (
            origin.generation,
            origin.sender_node,
        ):
            raise PeerContractError("signed agent origin does not hold the current generation")
        if not self.writes.admit_inbound(principal, target):
            raise PrincipalNotAuthorizedError(principal.value)
        if offered.generation > held.generation:
            _ = self._read_authority(target)
            self._commit_observation(trust, origin.agent, packet)

    def _observe_redirect(
        self, message: AgentMessage, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> None:
        routed = PeerInbound.model_validate_json(attempt.body).routed_generation
        if reply.body != redirect_body(attempt, reply.placement):
            raise PeerContractError(
                "agent message redirect does not bind the attempt and placement evidence"
            )
        with self.writes.node.commit_gate:
            trust = self._trust()
            self._authenticate_reply(trust, message, attempt, reply, action=INBOX_REDIRECT)
            held = self._known_placement(message.target)
            offered = accept_redirect(
                trust, held=held, routed_generation=routed, chain=reply.placement
            )
            if offered.generation != reply.envelope.generation:
                raise PeerContractError(
                    "agent message redirect does not match the offered placement"
                )
            if offered.generation > held.generation:
                self._commit_observation(trust, message.target, reply)

    def _commit_observation(
        self, trust: ClusterTrust, agent: UUID, packet: AgentMessagePacket
    ) -> None:
        database = self._database(agent)
        database.parent.mkdir(parents=True, exist_ok=True)
        store = self._authority(agent)
        with self._write(self._database(agent)) as conn:
            store.create_schema(conn)
            store.observe(conn, trust=trust, chain=packet.placement)

    def _known_placement(self, agent: UUID) -> PlacementPrefix:
        database = self._database(agent)
        if database.is_file():
            return self._read_authority(agent).placement
        return PlacementPrefix(self.writes.node.membership.cluster_id, agent)

    def _require_received_route(self, route: PlacementPrefix, routed: int) -> None:
        if route.owner_node != self.writes.node.local_node:
            raise NotCurrentOwnerError("agent message recipient is not owned by the addressed node")
        if route.generation < routed:
            raise UnprovenFutureRouteError(routed, route.generation)
        if route.generation > routed:
            raise StaleOwnerRouteError(routed, route.generation)

    def _target_state(self, message: AgentMessage, source: AuthorityState) -> AuthorityState:
        if message.target == message.source:
            return source
        return self._read_authority(message.target)

    def _read_authority(self, agent: UUID) -> AuthorityState:
        database = self._database(agent)
        if not database.is_file():
            raise NotCurrentOwnerError(f"no committed placement for agent {agent}")
        with read_transaction(database, timeout_s=self.writes.node.timeout_s) as conn:
            return self._authority(agent).read(conn)

    @contextmanager
    def _source_transaction(
        self, source: UUID, *, write: bool = True
    ) -> Generator[tuple[Connection, ClusterTrust, AgentAuthorityStore]]:
        with self.writes.node.commit_gate:
            trust = self._trust()
            database = self._database(source)
            if not database.is_file():
                raise NotCurrentOwnerError(f"no committed placement for agent {source}")
            store = self._authority(source)
            transaction = (
                self._write(database)
                if write
                else read_transaction(database, timeout_s=self.writes.node.timeout_s)
            )
            with transaction as conn:
                state = store.read(conn)
                if (
                    state.status is AuthorityStatus.FROZEN
                    and state.placement.owner_node == self.writes.node.local_node
                ):
                    raise AgentFrozenError(f"agent {source} is frozen for transfer")
                if not state.writable:
                    raise NotCurrentOwnerError(f"agent {source} has no active local owner")
                if write:
                    install_outbox(conn)
                yield conn, trust, store

    def _database(self, agent: UUID) -> Path:
        database = self.writes.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    def _write(self, database: Path) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return write_transaction(database, darwin=node.darwin, timeout_s=node.timeout_s)

    def _authority(self, agent: UUID) -> AgentAuthorityStore:
        node = self.writes.node
        return AgentAuthorityStore(node.membership.cluster_id, agent, local_node=node.local_node)

    def _trust(self) -> ClusterTrust:
        node = self.writes.node
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            trust = node.membership.read(conn)
        if trust is None:
            raise NotCurrentOwnerError("signed node membership has not been installed")
        _ = trust.require_active(node.local_node)
        return trust
