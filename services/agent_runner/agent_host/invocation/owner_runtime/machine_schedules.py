from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection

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
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode

_LOCAL_CUSTODY = CustodyGate(is_owner=True, frozen=False, owner_generation=0)


@dataclass(frozen=True, slots=True)
class MachineScheduleHost:
    node: OwnerLocalNode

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
