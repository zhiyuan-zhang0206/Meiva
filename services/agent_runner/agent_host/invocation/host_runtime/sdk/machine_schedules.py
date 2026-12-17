from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
    machine_schedule_principal,
)
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.daemon.schedules.host_definition import ScheduleWake
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionStoreResult,
)
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    claim_occurrence,
    read_occurrence,
    transition_occurrence,
)
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.wake.schedule_manager.host_local import HostScheduleConfigurationError

_LOCAL_CUSTODY = CustodyGate(is_host=True, frozen=False, host_generation=0)


@dataclass(frozen=True, slots=True)
class MachineScheduleHost:
    node: HostLocalNode

    def authorize(self, public_key: bytes) -> None:
        with self.schedule_transaction(self.node.local_node, write=False) as (conn, _):
            trust = self.node.membership.read(conn)
            if trust is None or trust.require_active(self.node.local_node) != public_key:
                raise ValueError("machine schedules require the enrolled local node key")

    def occurrence_store(
        self, owner: str, /, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort:
        del settle_while_frozen
        self._require_node(owner)
        return self

    def schedule_state(self, owner: str, /) -> Path:
        self._require_node(owner)
        directory = self.node.node_database.parent / "schedule-runs"
        if directory.resolve() != directory:
            raise ValueError("machine schedule evidence directory must belong to the node")
        return directory

    @contextmanager
    def schedule_transaction(
        self, owner: str, /, *, write: bool
    ) -> Generator[tuple[Connection, CustodyGate]]:
        self._require_node(owner)
        with self.node.commit_gate, self._transaction(write=write) as conn:
            yield conn, _LOCAL_CUSTODY

    @contextmanager
    def _transaction(self, *, write: bool) -> Generator[Connection]:
        database = self.node.node_database
        if database.resolve() != database or not database.is_file():
            raise ValueError("machine schedules require a canonical, initialized node database")
        with self._open(database, write=write) as conn:
            trust = self.node.membership.read(conn)
            if trust is None:
                raise ValueError("machine schedules require committed node membership")
            _ = trust.require_active(self.node.local_node)
            MachineScheduleScope(trust.cluster_id, self.node.local_node).require(conn)
            yield conn

    def _open(self, database: Path, *, write: bool) -> AbstractContextManager[Connection]:
        if write:
            return write_transaction(
                database, darwin=self.node.darwin, timeout_s=self.node.timeout_s
            )
        return read_transaction(database, timeout_s=self.node.timeout_s)

    def _require_node(self, owner: str) -> None:
        if owner != self.node.local_node:
            raise ValueError("this host can only write schedules owned by its local node")

    def start_occurrence[Run](
        self,
        owner: str,
        /,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]:
        self._require_node(owner)
        with self.node.commit_gate:
            with self._transaction(write=True) as conn:
                claim = claim_occurrence(conn, key, _LOCAL_CUSTODY, admitted_at=admitted_at)
            if not claim.inserted or claim.record is None:
                return claim, None
            return claim, start(claim.record)

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        with self.schedule_transaction(self.node.local_node, write=False) as (conn, _):
            return read_occurrence(conn, key)

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        with self.schedule_transaction(self.node.local_node, write=True) as (conn, custody):
            return claim_occurrence(conn, key, custody)

    def transition_occurrence(
        self, key: OccurrenceKey, transition: OccurrenceTransition, *, expected_generation: int
    ) -> TransitionStoreResult:
        with self.schedule_transaction(self.node.local_node, write=True) as (conn, custody):
            existing = read_occurrence(conn, key)
            if existing is None:
                raise KeyError(key)
            return transition_occurrence(
                conn, existing, transition, custody, expected_generation=expected_generation
            )


_REFUSED = (
    AgentFrozenError,
    NotCurrentHostError,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
    ValueError,
)


def _operation_key(scope: str, occurrence: OccurrenceKey) -> OperationKey:
    digest = body_digest(
        canonical_json(
            {
                "domain": "meiva.schedule-wake-delivery.v1",
                "owner": scope,
                "schedule": occurrence.schedule_id,
                "nominal_slot": occurrence.nominal_fire_at_iso,
            }
        )
    )
    return OperationKey(f"schedule-wake:{digest}")


@dataclass(frozen=True, slots=True)
class ScheduleWakeDelivery:
    writes: HostLocalWrites
    agent_outbox: AgentMessageDelivery | None

    def agent(self, owner: UUID, key: OccurrenceKey, wake: ScheduleWake) -> bool:
        if self.agent_outbox is None:
            raise HostScheduleConfigurationError("agent wake requires the owner Agent outbox")
        try:
            result = self.agent_outbox.enqueue(
                owner, wake.agent, _operation_key(f"agent:{owner}", key), wake.content, kind="chat"
            )
        except _REFUSED as exc:
            raise HostScheduleConfigurationError(
                "agent schedule wake is waiting for admission"
            ) from exc
        return result.receipt is not None

    def machine(self, owner: str, key: OccurrenceKey, wake: ScheduleWake) -> bool:
        principal = machine_schedule_principal(owner)
        if owner != self.writes.node.local_node:
            raise HostScheduleConfigurationError("machine wake requires the original node")
        try:
            _, route, _ = self.writes.read_route_snapshot(wake.agent)
            if route.host_node != owner:
                raise NotCurrentHostError("machine wake target must be on the same node")
            _ = self.writes.accept(
                InboundRequest(
                    wake.agent,
                    route.generation,
                    principal,
                    _operation_key(principal.value, key),
                    "chat",
                    wake.content,
                )
            )
        except _REFUSED as exc:
            raise HostScheduleConfigurationError(
                "machine schedule wake is waiting for its local target"
            ) from exc
        return True
