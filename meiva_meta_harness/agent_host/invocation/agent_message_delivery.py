# meiva:link meiva_meta_harness/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.inbox_delivery import InboxDelivery, delivery_argument
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.identity import parse_agent_uuid
from meiva_meta_harness.domain.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    MessageNotDeliveredError,
    NotCurrentHostError,
    NotHomeError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    machine_schedule_principal,
    request_digest,
)
from meiva_meta_harness.domain.peer_contract.authority import AuthorityStatus
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.host.net.peer_exchange import (
    NOT_HOME_STATUS,
    PeerHTTPStatusError,
    PeerUnreachableError,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .agent_message_wire import (
    INBOX_ACCEPT,
    INBOX_ACCEPT_NODE,
    INBOX_ACK,
    MAX_AGENT_MESSAGE_BODY_BYTES,
    AckBody,
    AgentMessagePacket,
    PeerInbound,
)
from .host_local import HostLocalWrites

# What another host may send for its node, and for one of its Agents.
_NODE_KINDS = frozenset({InboxKind.SCHEDULE})
_AGENT_KINDS = frozenset({InboxKind.PEER, InboxKind.SCHEDULE})
# The statuses with which a receiving host says it took nothing: refused, not its Agent, or
# unable to write.
_REFUSALS = frozenset({403, 422, 503})

PeerMessageExchange = Callable[[AgentMessagePacket], Awaitable[AgentMessagePacket]]


@dataclass(frozen=True, slots=True)
class AgentHome:
    """The node that hosts an Agent."""

    node: str


class AgentLocator(Protocol):
    """Finds the node hosting an Agent this node does not host, by asking the hosts themselves."""

    async def locate(self, agent: UUID) -> AgentHome | None: ...


@dataclass(frozen=True, slots=True)
class _Outgoing:
    """One message on its way: the sending Agent, or None for this node's schedules."""

    sender: UUID | None
    request: InboundRequest

    def packet(self, local: str, audience: str) -> AgentMessagePacket:
        request = self.request
        body = PeerInbound(
            agent=str(request.agent),
            operation_key=request.operation_key.value,
            kind=request.kind,
            content=request.content,
            payload_json=request.payload_json,
            delivery=request.delivery,
        ).body()
        if self.sender is None:
            return AgentMessagePacket(local, audience, request.agent, INBOX_ACCEPT_NODE, body)
        return AgentMessagePacket(local, audience, self.sender, INBOX_ACCEPT, body)


# meiva:note
# A send is one direct call: it returns once the message is in the target's inbox and raises
# otherwise. Nothing is queued on the sending side and nothing is sent later. The receiver
# deduplicates by sending principal and operation key, so sending again with the same key is
# safe when the outcome is unknown.
@dataclass(frozen=True, slots=True)
class AgentMessageDelivery:
    writes: HostLocalWrites
    locator: AgentLocator | None = None
    exchange: PeerMessageExchange | None = None

    async def send(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: InboxKind,
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        authorize_source: Callable[[Connection], None] | None = None,
    ) -> DeliveryReceipt:
        """Put an Agent's message in the target's inbox."""
        sender = parse_agent_uuid(source)
        request = InboundRequest(
            parse_agent_uuid(target),
            OriginPrincipal(f"agent:{sender}"),
            operation_key,
            kind,
            content,
            payload_json,
            **delivery_argument(delivery),
        )
        outgoing = _Outgoing(sender, request)
        _ = outgoing.packet(self.writes.node.local_node, "")  # refuse an oversized body first
        await asyncio.to_thread(self._authorize_sender, sender, authorize_source)
        return await self._send(outgoing)

    async def send_from_node(
        self, target: UUID, operation_key: OperationKey, content: str
    ) -> DeliveryReceipt:
        """Put a node schedule's message in the target's inbox."""
        request = InboundRequest(
            parse_agent_uuid(target),
            machine_schedule_principal(self.writes.node.local_node),
            operation_key,
            InboxKind.SCHEDULE,
            content,
        )
        return await self._send(_Outgoing(None, request))

    def _authorize_sender(
        self, sender: UUID, authorize_source: Callable[[Connection], None] | None
    ) -> None:
        with self.writes.node.commit_gate:
            database = self._database(sender)
            if not database.is_file():
                raise NotCurrentHostError(f"no agent database for agent {sender}")
            with AGENT_DB.read(database, timeout_s=self.writes.node.timeout_s) as conn:
                if not self.writes.authority(conn, sender).writable:
                    raise NotCurrentHostError(f"agent {sender} has no active local host")
                if authorize_source is not None:
                    authorize_source(conn)

    # A target that just moved answers `not_home`: nothing was taken there, so the directory is
    # asked once more.
    async def _send(self, outgoing: _Outgoing) -> DeliveryReceipt:
        target = outgoing.request.agent
        with suppress(NotHomeError):
            return await self._send_to(await self._target_home(target), outgoing)
        try:
            return await self._send_to(await self._target_home(target), outgoing)
        except NotHomeError as error:
            raise MessageNotDeliveredError(
                f"Not delivered: agent {target} is moving between machines ({error})."
            ) from error

    async def _target_home(self, target: UUID) -> AgentHome:
        try:
            home = await self.home_of(target)
        except ConnectionError as error:
            raise MessageNotDeliveredError(
                f"Not delivered: cannot tell which machine hosts agent {target} ({error})."
            ) from error
        if home is None:
            raise MessageNotDeliveredError(f"Not delivered: no machine hosts agent {target}.")
        return home

    async def _send_to(self, home: AgentHome, outgoing: _Outgoing) -> DeliveryReceipt:
        request, local = outgoing.request, self.writes.node.local_node
        if home.node == local:
            return (await asyncio.to_thread(self.writes.accept, request)).receipt
        self.writes.require_known_host(home.node)
        attempt = outgoing.packet(local, home.node)
        unknown = (
            f"No receipt from machine {home.node}: the message to agent {request.agent} may have "
            "been delivered. Sending it again with operation_key "
            f"{request.operation_key.value!r} is safe."
        )
        unreachable = (
            f"Not delivered: machine {home.node}, which hosts agent {request.agent}, "
            "cannot be reached."
        )
        if self.exchange is None:
            raise MessageNotDeliveredError(unreachable)
        try:
            return self._receipt(request, attempt, await self.exchange(attempt))
        except PeerUnreachableError as error:
            raise MessageNotDeliveredError(f"{unreachable} ({error})") from error
        except PeerHTTPStatusError as error:
            if error.status == NOT_HOME_STATUS:
                raise NotHomeError(request.agent, None) from error
            if error.status == 409:
                raise OperationKeyConflictError(
                    "operation key already identifies a different agent message"
                ) from error
            if error.status in _REFUSALS:
                raise MessageNotDeliveredError(
                    f"Not delivered: machine {home.node} refused the message (HTTP {error.status})."
                ) from error
            raise MessageNotDeliveredError(f"{unknown} ({error})") from error
        except (ConnectionError, PeerContractError) as error:
            raise MessageNotDeliveredError(f"{unknown} ({error})") from error

    def _receipt(
        self, request: InboundRequest, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> DeliveryReceipt:
        if (reply.action, reply.sender, reply.audience, reply.agent) != (
            INBOX_ACK,
            attempt.audience,
            self.writes.node.local_node,
            request.agent,
        ):
            raise PeerContractError("agent message reply is from a different target or node")
        ack = AckBody.decode(reply.body)
        if ack.attempt != attempt.attempt_digest or ack.digest != request_digest(request):
            raise PeerContractError("agent message acknowledgement does not match the attempt")
        return DeliveryReceipt(
            request.agent, request.principal, request.operation_key, ack.digest, ack.inbox_id
        )

    async def home_of(self, agent: UUID) -> AgentHome | None:
        """This node when it hosts the Agent, else the host the cluster directory reports."""
        local = await asyncio.to_thread(self.local_home, agent)
        if local is not None or self.locator is None:
            return local
        return await self.locator.locate(agent)

    def local_home(self, agent: UUID) -> AgentHome | None:
        """This node when its registry names it the Agent's host; None for any other Agent."""
        database = self._database(agent)
        if not database.is_file():
            return None
        with AGENT_DB.read(database, timeout_s=self.writes.node.timeout_s) as conn:
            state = self.writes.authority(conn, agent)
        local = self.writes.node.local_node
        if state.host_node != local or state.status is not AuthorityStatus.ACTIVE:
            return None
        return AgentHome(local)

    def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Accept one message for an Agent this node hosts; the peer route admitted the sender."""
        if len(packet.body) > MAX_AGENT_MESSAGE_BODY_BYTES:
            raise PeerContractError("agent message exceeds the peer body limit")
        inbound = PeerInbound.model_validate_json(packet.body)
        if packet.action == INBOX_ACCEPT:
            principal = OriginPrincipal(f"agent:{parse_agent_uuid(packet.agent)}")
        elif packet.action == INBOX_ACCEPT_NODE:
            # A node schedule of the member that sent the packet; it names the target as `agent`.
            if str(packet.agent) != inbound.agent:
                raise PeerContractError("node message packet names another target")
            principal = machine_schedule_principal(packet.sender)
        else:
            raise PeerContractError("agent message peer request has an unknown action")
        if inbound.kind not in (_NODE_KINDS if principal.is_host_schedule() else _AGENT_KINDS):
            raise PeerContractError("agent message peer request has a kind its sender cannot use")
        request = inbound.inbound(principal)
        host = self.writes.read_route_snapshot(request.agent).host_node
        if host != self.writes.node.local_node:
            raise NotHomeError(request.agent, host)
        if not self._database(request.agent).is_file():
            raise NotCurrentHostError("agent message recipient is inactive on this node")
        receipt = self.writes.accept(request).receipt
        body = AckBody(
            attempt=packet.attempt_digest,
            digest=receipt.digest,
            inbox_id=receipt.inbox_id,
        ).body()
        return AgentMessagePacket(
            self.writes.node.local_node, packet.sender, request.agent, INBOX_ACK, body
        )

    def _database(self, agent: UUID) -> Path:
        database = self.writes.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database
