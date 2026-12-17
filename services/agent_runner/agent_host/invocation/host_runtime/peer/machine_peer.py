import asyncio
import logging
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    machine_schedule_principal,
    request_digest,
)
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
)
from base.daemon.schedules.host_definition import ScheduleWake, read_host_schedule
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.sqlite_store import MachineScheduleScope, read_occurrence
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
    PeerMessageExchange,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AckBody,
    AgentMessagePacket,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

MACHINE_SUBMIT = "machine-schedule.submit"
MACHINE_LOOKUP = "machine-schedule.lookup"
MACHINE_ACK = "machine-schedule.ack"

type ScheduleNumber = Annotated[int, Field(gt=0, le=2**63 - 1)]
type Generation = Annotated[int, Field(ge=0, le=2**63 - 1)]


class MachineScheduleSend(BaseModel):
    """One machine schedule wake for an Agent another member hosts.

    The receiving node derives the machine schedule principal from the sender the peer route
    admitted, so the request names no source node and carries no operator grant.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schedule: ScheduleNumber
    generation: Generation
    nominal_fire_at: str
    caller_birth: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    ordinal: ScheduleNumber
    wake: ScheduleWake

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))

    @property
    def target(self) -> UUID:
        return self.wake.agent

    def slot(self) -> OccurrenceKey:
        slot = OccurrenceKey.from_iso(str(self.schedule), self.nominal_fire_at)
        if slot.nominal_fire_at_iso != self.nominal_fire_at:
            raise PeerContractError("machine schedule occurrence is not canonical")
        return slot

    def key(self, source: str) -> OperationKey:
        stable: dict[str, object] = {
            "domain": "meiva.machine-schedule-call.v2",
            "source": source,
            "schedule": self.schedule,
            "target": str(self.target),
            "slot": self.nominal_fire_at,
            "caller": self.caller_birth,
            "ordinal": self.ordinal,
        }
        return OperationKey(f"machine-schedule:{body_digest(canonical_json(stable))}")

    def inbound(self, source: str) -> InboundRequest:
        _ = self.slot()
        return InboundRequest(
            self.target,
            self.generation,
            machine_schedule_principal(source),
            self.key(source),
            "chat",
            self.wake.content,
        )

    @classmethod
    def decode(cls, raw: bytes) -> "MachineScheduleSend":
        request = cls.model_validate_json(raw)
        if request.wire() != raw:
            raise PeerContractError("machine schedule request is not canonical")
        return request


_log = logging.getLogger(__name__)

_TABLE = "machine_schedule_remote_effects"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS machine_schedule_remote_effects (
    operation_key TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    nominal_fire_at TEXT NOT NULL,
    request BLOB NOT NULL,
    acknowledgement TEXT
) STRICT, WITHOUT ROWID
"""


class MachineScheduleReceiptUnavailableError(ConnectionError): ...


@dataclass(frozen=True, slots=True)
class MachineSchedulePeer:
    """Delivers this node's machine schedule wakes to Agents other members host.

    The cluster token and the signed membership authorize the sending node; the receiving node
    checks that it hosts the target Agent. The sender finds the target's host through the same
    peer directory as Agent messages.
    """

    writes: HostLocalWrites
    delivery: AgentMessageDelivery

    def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        """Accept or look up one wake from another member; the peer route admitted the sender."""
        if packet.action not in {MACHINE_SUBMIT, MACHINE_LOOKUP}:
            raise PeerContractError("machine schedule peer request has an unknown action")
        request = MachineScheduleSend.decode(packet.body)
        inbound = request.inbound(packet.sender)

        def authorize(_trust: ClusterTrust, target: AuthorityState) -> None:
            if not target.writable or target.placement.generation != request.generation:
                raise NotCurrentHostError("machine schedule target placement changed")

        result = self.writes.peer_inbound_receipt(
            inbound, commit=packet.action == MACHINE_SUBMIT, authorize=authorize
        )
        if result is None:
            raise MachineScheduleReceiptUnavailableError(
                "target has no confirmed machine schedule receipt"
            )
        receipt = result.receipt
        ack = AckBody(
            attempt=packet.attempt_digest,
            digest=receipt.digest,
            receipt_generation=receipt.generation,
            inbox_id=receipt.inbox_id,
        )
        return AgentMessagePacket(
            self.writes.node.local_node, packet.sender, request.target, MACHINE_ACK, ack.body()
        )

    def hosts_locally(self, target: UUID) -> bool:
        return self.delivery.local_home(target) is not None

    async def send(
        self,
        slot: OccurrenceKey,
        target: UUID,
        caller_birth: str,
        ordinal: int,
        content: str,
        exchange: PeerMessageExchange,
    ) -> None:
        home = await self.delivery.home_of(target)
        if home is None or home.node == self.writes.node.local_node:
            raise MachineScheduleReceiptUnavailableError(
                "machine schedule target has no known remote host"
            )
        request = MachineScheduleSend(
            schedule=int(slot.schedule_id),
            generation=home.generation,
            nominal_fire_at=slot.nominal_fire_at_iso,
            caller_birth=caller_birth,
            ordinal=ordinal,
            wake=ScheduleWake(agent=target, content=content),
        )
        status = await asyncio.to_thread(self._reserve, slot, request)
        if status == "confirmed":
            return
        attempt = self._packet(request, home.node, lookup=status == "pending")
        try:
            reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
        except (ConnectionError, TimeoutError):
            if status == "pending":
                self.delivery.forget_home(target)
                raise MachineScheduleReceiptUnavailableError(
                    "machine schedule receipt remains unknown"
                ) from None
            attempt = self._packet(request, home.node, lookup=True)
            try:
                reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
            except (ConnectionError, TimeoutError):
                self.delivery.forget_home(target)
                raise MachineScheduleReceiptUnavailableError(
                    "machine schedule receipt remains unknown"
                ) from None
        await asyncio.to_thread(self._confirm, request, attempt, reply)

    async def reconcile_until_stop(
        self, exchange: PeerMessageExchange, stop: asyncio.Event, *, poll_s: float
    ) -> None:
        while not stop.is_set():
            try:
                await self.reconcile_pending(exchange)
            except PeerContractError as error:
                _log.warning("Machine schedule receipts cannot be reconciled: %s", error)
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=max(poll_s, 1.0))

    async def reconcile_pending(self, exchange: PeerMessageExchange) -> None:
        for request in await asyncio.to_thread(self._pending):
            home = await self.delivery.home_of(request.target)
            if home is None or home.node == self.writes.node.local_node:
                continue
            attempt = self._packet(request, home.node, lookup=True)
            try:
                reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
                await asyncio.to_thread(self._confirm, request, attempt, reply)
            except (ConnectionError, TimeoutError, PeerContractError):
                self.delivery.forget_home(request.target)
                continue

    def _packet(
        self, request: MachineScheduleSend, audience: str, *, lookup: bool
    ) -> AgentMessagePacket:
        return AgentMessagePacket(
            self.writes.node.local_node,
            audience,
            request.target,
            MACHINE_LOOKUP if lookup else MACHINE_SUBMIT,
            request.wire(),
        )

    def _pending(self) -> tuple[MachineScheduleSend, ...]:
        with self._source_db(write=False) as (conn, _):
            if not self._has_schema(conn):
                return ()
            rows = conn.execute(
                "SELECT request FROM machine_schedule_remote_effects "
                "WHERE acknowledgement IS NULL ORDER BY nominal_fire_at, operation_key LIMIT 32"
            )
            requests: list[MachineScheduleSend] = []
            for row in object_sequence(rows.fetchall()):
                match row:
                    case (bytes() as raw,):
                        try:
                            requests.append(MachineScheduleSend.decode(raw))
                        except ValueError as error:
                            raise PeerContractError(
                                "invalid stored machine schedule intent"
                            ) from error
                    case _:
                        raise PeerContractError("invalid stored machine schedule intent")
            return tuple(requests)

    def _reserve(
        self, slot: OccurrenceKey, request: MachineScheduleSend
    ) -> Literal["new", "pending", "confirmed"]:
        with self._source_db(write=True) as (conn, _):
            if str(request.schedule) != slot.schedule_id or request.slot() != slot:
                raise PeerContractError("machine schedule send is outside its claimed slot")
            if read_host_schedule(conn, request.schedule) is None:
                raise PeerContractError("machine schedule send has no stored definition")
            if read_occurrence(conn, slot) != OccurrenceRecord(slot, OccurrenceState.CLAIMED, 0):
                raise NotCurrentHostError("machine schedule owner no longer holds this slot")
            _ = conn.execute(_SCHEMA)
            key = request.key(self.writes.node.local_node).value
            row = object_of(
                conn.execute(
                    "SELECT request, acknowledgement FROM machine_schedule_remote_effects WHERE operation_key = ?",
                    (key,),
                ).fetchone
            )
            if row is not None:
                match row:
                    case (bytes() as previous, None) if previous == request.wire():
                        return "pending"
                    case (bytes() as previous, str() as acknowledgement) if (
                        previous == request.wire() and len(acknowledgement) == 64
                    ):
                        return "confirmed"
                    case _:
                        raise OperationKeyConflictError(
                            "machine schedule call differs from its durable intent"
                        )
            _ = conn.execute(
                "INSERT INTO machine_schedule_remote_effects "
                "(operation_key, schedule_id, nominal_fire_at, request, acknowledgement) "
                "VALUES (?, ?, ?, ?, NULL)",
                (key, *slot.as_tuple(), request.wire()),
            )
            return "new"

    def _confirm(
        self, request: MachineScheduleSend, attempt: AgentMessagePacket, reply: AgentMessagePacket
    ) -> None:
        local = self.writes.node.local_node
        if (reply.action, reply.sender, reply.audience, reply.agent) != (
            MACHINE_ACK,
            attempt.audience,
            local,
            request.target,
        ):
            raise PeerContractError("machine schedule receipt is from a different target or node")
        ack = AckBody.decode(reply.body)
        if (ack.attempt, ack.digest, ack.receipt_generation) != (
            attempt.attempt_digest,
            request_digest(request.inbound(local)),
            request.generation,
        ):
            raise PeerContractError("machine schedule receipt differs from the attempted delivery")
        with self._source_db(write=True) as (conn, _):
            updated = conn.execute(
                "UPDATE machine_schedule_remote_effects SET acknowledgement = ? "
                "WHERE operation_key = ? AND request = ?",
                (reply.attempt_digest, request.key(local).value, request.wire()),
            )
            if updated.rowcount != 1:
                raise PeerContractError("machine schedule receipt has no matching durable intent")

    def has_pending(self, slot: OccurrenceKey) -> bool:
        with self._source_db(write=False) as (conn, _):
            return (
                self._has_schema(conn)
                and conn.execute(
                    "SELECT 1 FROM machine_schedule_remote_effects "
                    "WHERE schedule_id = ? AND nominal_fire_at = ? AND acknowledgement IS NULL LIMIT 1",
                    slot.as_tuple(),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _has_schema(conn: Connection) -> bool:
        return (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name = ?", (_TABLE,)).fetchone()
            is not None
        )

    @contextmanager
    def _source_db(self, *, write: bool) -> Generator[tuple[Connection, ClusterTrust]]:
        node = self.writes.node
        transaction = (
            write_transaction(node.node_database, darwin=node.darwin, timeout_s=node.timeout_s)
            if write
            else read_transaction(node.node_database, timeout_s=node.timeout_s)
        )
        with node.commit_gate, transaction as conn:
            trust = node.membership.read(conn)
            if trust is None:
                raise NotCurrentHostError("machine schedule peer requires committed membership")
            _ = trust.require_active(node.local_node)
            MachineScheduleScope(trust.cluster_id, node.local_node).require(conn)
            yield conn, trust
