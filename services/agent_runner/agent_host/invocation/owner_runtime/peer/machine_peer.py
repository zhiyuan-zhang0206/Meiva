import asyncio
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError, OperationKeyConflictError
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError, body_digest
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.owner_definition import ScheduleWake, read_owner_schedule
from base.daemon.schedules.sqlite_store import MachineScheduleScope, read_occurrence
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.agent_message_delivery import PeerMessageExchange
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AckBody,
    AgentMessagePacket,
    AgentMessageScope,
    signed_message_packet,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .machine_peer_wire import (
    MACHINE_ACK,
    MACHINE_SUBMIT,
    MachineScheduleGrant,
    MachineScheduleSend,
    authenticate_machine_schedule,
    machine_schedule_packet,
    verify_machine_schedule_ack,
)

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
    writes: OwnerLocalWrites
    sign: Callable[[bytes], bytes]
    grants: Mapping[str, MachineScheduleGrant]

    def receive(self, packet: AgentMessagePacket) -> AgentMessagePacket:
        request = MachineScheduleSend.model_validate_json(packet.body)
        grant = self.grants.get(request.grant)
        if grant is None:
            raise PeerContractError("machine schedule peer has no operator grant")
        node = self.writes.node.local_node

        def authorize(trust: ClusterTrust, target: AuthorityState) -> None:
            _ = authenticate_machine_schedule(
                trust, packet, grant, node=node, target=target.placement
            )

        result = self.writes.peer_inbound_receipt(
            request.inbound(grant),
            commit=packet.envelope.action == MACHINE_SUBMIT,
            authorize=authorize,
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
        return signed_message_packet(
            self.sign,
            AgentMessageScope(grant.cluster, node, grant.source, grant.target, grant.generation),
            action=MACHINE_ACK,
            body=ack.body(),
        )

    def approved_route(self, schedule: str, target: UUID) -> MachineScheduleGrant | None:
        return next(
            (
                grant
                for grant in self.grants.values()
                if (grant.source, str(grant.schedule), grant.target)
                == (self.writes.node.local_node, schedule, target)
            ),
            None,
        )

    async def send(
        self,
        grant: MachineScheduleGrant,
        slot: OccurrenceKey,
        caller_birth: str,
        ordinal: int,
        content: str,
        exchange: PeerMessageExchange,
    ) -> None:
        request = MachineScheduleSend(
            grant=body_digest(grant.wire()),
            nominal_fire_at=slot.nominal_fire_at_iso,
            caller_birth=caller_birth,
            ordinal=ordinal,
            wake=ScheduleWake(agent=grant.target, content=content),
        )
        status = await asyncio.to_thread(self._reserve, grant, slot, request)
        if status == "confirmed":
            return
        attempt = machine_schedule_packet(self.sign, grant, request, lookup=status == "pending")
        try:
            reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
        except (ConnectionError, TimeoutError):
            if status == "pending":
                raise MachineScheduleReceiptUnavailableError(
                    "machine schedule receipt remains unknown"
                ) from None
            attempt = machine_schedule_packet(self.sign, grant, request, lookup=True)
            try:
                reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
            except (ConnectionError, TimeoutError):
                raise MachineScheduleReceiptUnavailableError(
                    "machine schedule receipt remains unknown"
                ) from None
        await asyncio.to_thread(self._confirm, grant, request, attempt, reply)

    async def reconcile_until_stop(
        self, exchange: PeerMessageExchange, stop: asyncio.Event, *, poll_s: float
    ) -> None:
        while not stop.is_set():
            await self.reconcile_pending(exchange)
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=max(poll_s, 1.0))

    async def reconcile_pending(self, exchange: PeerMessageExchange) -> None:
        for request in await asyncio.to_thread(self._pending):
            grant = self.grants.get(request.grant)
            if grant is None or grant.source != self.writes.node.local_node:
                continue
            attempt = machine_schedule_packet(self.sign, grant, request, lookup=True)
            try:
                reply = await asyncio.wait_for(exchange(attempt), timeout=2.0)
                await asyncio.to_thread(self._confirm, grant, request, attempt, reply)
            except (ConnectionError, TimeoutError, PeerContractError):
                continue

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
                        requests.append(MachineScheduleSend.model_validate_json(raw))
                    case _:
                        raise PeerContractError("invalid stored machine schedule intent")
            return tuple(requests)

    def _reserve(
        self, grant: MachineScheduleGrant, slot: OccurrenceKey, request: MachineScheduleSend
    ) -> Literal["new", "pending", "confirmed"]:
        with self._source_db(write=True) as (conn, trust):
            if (
                self.grants.get(request.grant) != grant
                or str(grant.schedule) != slot.schedule_id
                or self.writes.node.local_node != grant.source
            ):
                raise PeerContractError(
                    "machine schedule send is outside its approved owner or slot"
                )
            _ = trust.require_active(grant.audience)
            definition = read_owner_schedule(conn, grant.schedule)
            if definition is None or definition.script_digest != grant.script_digest:
                raise PeerContractError(
                    "machine schedule peer approval differs from the stored script"
                )
            if read_occurrence(conn, slot) != OccurrenceRecord(slot, OccurrenceState.CLAIMED, 0):
                raise NotCurrentOwnerError("machine schedule owner no longer holds this slot")
            _ = conn.execute(_SCHEMA)
            key = request.key().value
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
        self,
        grant: MachineScheduleGrant,
        request: MachineScheduleSend,
        attempt: AgentMessagePacket,
        reply: AgentMessagePacket,
    ) -> None:
        with self._source_db(write=True) as (conn, trust):
            _ = verify_machine_schedule_ack(trust, grant, request, attempt, reply)
            updated = conn.execute(
                "UPDATE machine_schedule_remote_effects SET acknowledgement = ? "
                "WHERE operation_key = ? AND request = ?",
                (reply.attempt_digest, request.key().value, request.wire()),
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
                raise NotCurrentOwnerError("machine schedule peer requires committed membership")
            _ = trust.require_active(node.local_node)
            MachineScheduleScope(trust.cluster_id, node.local_node).require(conn)
            yield conn, trust
