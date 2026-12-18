from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from uuid import UUID

from base.agents.inbox import sqlite_store
from base.agents.inbox.host_write import (
    AgentFrozenError,
    DeliveryResult,
    HostFacts,
    HostWake,
    InboundRequest,
    Insert,
    NotCurrentHostError,
    OriginPrincipal,
    decide_inbound,
    require_inbound_authority,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.delivery.read_state import (
    initialize_read_state,
)
from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema
from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import PlacementLink, PlacementPrefix
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust, MembershipDocument
from base.db.sqlite.agent_migration import ensure_agent_db_migrated, migrate_agent_db
from base.db.sqlite.write import read_transaction, write_transaction

from .host_turn_types import HostScopeCheck

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HostLocalNode:
    agent_state_dir: Path
    node_database: Path
    membership: MembershipLog
    local_node: str
    darwin: bool
    timeout_s: float
    commit_gate: AbstractContextManager[object]
    _migrated_dbs: dict[Path, tuple[int, int]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _migrated_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def ensure_agent_migrated(self, database: Path) -> None:
        try:
            st = database.stat()
        except FileNotFoundError:
            return
        identity = (st.st_dev, st.st_ino)
        with self._migrated_lock:
            if self._migrated_dbs.get(database) == identity:
                return
        _ = ensure_agent_db_migrated(database, darwin=self.darwin, timeout_s=self.timeout_s)
        with self._migrated_lock:
            self._migrated_dbs[database] = identity

    def is_agent_migrated(self, database: Path) -> bool:
        try:
            st = database.stat()
        except FileNotFoundError:
            return False
        identity = (st.st_dev, st.st_ino)
        with self._migrated_lock:
            return self._migrated_dbs.get(database) == identity

    def record_agent_migrated(self, database: Path) -> None:
        try:
            st = database.stat()
        except FileNotFoundError:
            return
        identity = (st.st_dev, st.st_ino)
        with self._migrated_lock:
            self._migrated_dbs[database] = identity


type _FileStamp = tuple[int, int, int]
type DatabaseStamp = tuple[_FileStamp, _FileStamp | None]


def _file_stamp(path: Path) -> _FileStamp | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _db_stamp(database: Path) -> DatabaseStamp | None:
    main = _file_stamp(database)
    if main is None:
        return None
    return main, _file_stamp(database.with_name(f"{database.name}-wal"))


@dataclass(frozen=True, slots=True)
class CachedRosterRow[Row]:
    stamp: DatabaseStamp
    row: Row | None


# meiva:note
# A roster reader's memory of each agent.db, keyed by the database and WAL file stamps (inode,
# mtime, size). Any writer, in this process or not, changes a stamp, so a changed Agent is read
# again; an unchanged one (most of a host's thousands of finished workers) is not opened at all.
# The stamp is taken before the read, so a write racing the read costs one more read, never a
# stale row.
class RosterCache[Row]:
    def __init__(self) -> None:
        self._rows: dict[UUID, CachedRosterRow[Row]] = {}
        self._lock = Lock()

    def get(self, agent: UUID, stamp: DatabaseStamp) -> CachedRosterRow[Row] | None:
        with self._lock:
            hit = self._rows.get(agent)
        return hit if hit is not None and hit.stamp == stamp else None

    def put(self, agent: UUID, stamp: DatabaseStamp, row: Row | None) -> None:
        with self._lock:
            self._rows[agent] = CachedRosterRow(stamp, row)


@dataclass(frozen=True, slots=True)
class HostLocalWrites:
    node: HostLocalNode
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake

    def ensure_agent_migrated(self, database: Path) -> None:
        self.node.ensure_agent_migrated(database)

    def _record_agent_migrated(self, database: Path) -> None:
        self.node.record_agent_migrated(database)

    def append_membership(self, document: MembershipDocument) -> None:
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            self.node.membership.create_schema(conn)
            self.node.membership.append(conn, document)

    def read_route_snapshot(
        self, target: UUID
    ) -> tuple[ClusterTrust, PlacementPrefix, tuple[PlacementLink, ...]]:
        return self.read_membership_snapshot(), *self.read_route_evidence(target)

    def read_route_evidence(
        self, target: UUID
    ) -> tuple[PlacementPrefix, tuple[PlacementLink, ...]]:
        database = self._agent_database(target)
        if not database.is_file():
            raise NotCurrentHostError(f"no known placement for agent {target}")
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            state, chain = self._authority(target).read_placement_evidence(conn)
        if state.placement.host_node is None:
            raise NotCurrentHostError(f"no known placement for agent {target}")
        return state.placement, chain

    def read_roster_placements(
        self, agents: Sequence[UUID], cache: RosterCache[PlacementPrefix] | None = None
    ) -> Generator[PlacementPrefix]:
        yield from self.read_roster_snapshots(
            agents, lambda _agent, _conn, state: state.placement, cache=cache
        )

    def read_roster_snapshots[Row](
        self,
        agents: Sequence[UUID],
        project: Callable[[UUID, Connection, AuthorityState], Row | None],
        *,
        membership_verified: bool = False,
        cache: RosterCache[Row] | None = None,
    ) -> Generator[Row]:
        """Each local Agent's projected row; a read path, so it never migrates a database.

        With `cache`, an agent.db is opened only when it or its WAL changed since the cached read,
        so a roster over thousands of finished workers costs file stats, not database opens.
        `project` must then depend only on the database and on facts fixed for the Agent.
        """
        if not agents:
            return
        if not membership_verified:
            _ = self.read_membership_snapshot()
        for agent in agents:
            database = self._agent_database(agent)
            stamp = _db_stamp(database)
            if stamp is None:
                continue
            if cache is not None and (hit := cache.get(agent, stamp)) is not None:
                row = hit.row
            else:
                try:
                    row = self._read_roster_row(agent, database, project)
                except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
                    _log.debug(
                        "Roster snapshot unavailable for agent %s: %s", agent, type(error).__name__
                    )
                    continue
                if cache is not None:
                    cache.put(agent, stamp, row)
            if row is not None:
                yield row

    def _read_roster_row[Row](
        self,
        agent: UUID,
        database: Path,
        project: Callable[[UUID, Connection, AuthorityState], Row | None],
    ) -> Row | None:
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            state = self._authority(agent).read(conn)
            if state.placement.host_node != self.node.local_node:
                return None
            return project(agent, conn, state)

    def activate(self, agent: UUID, chain: Sequence[PlacementLink]) -> None:
        with self.node.commit_gate:
            trust = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                authority = self._authority(agent)
                authority.create_schema(conn)
                authority.activate(conn, trust=trust, chain=chain)
                sqlite_store.install_inbox_schema(conn)
                ensure_publication_schema(conn)
                initialize_read_state(conn)

    def observe(self, agent: UUID, chain: Sequence[PlacementLink]) -> None:
        with self.node.commit_gate:
            trust = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                authority = self._authority(agent)
                authority.create_schema(conn)
                authority.observe(conn, trust=trust, chain=chain)

    def freeze_for_transfer(self, agent: UUID) -> None:
        with self._local_agent_transaction(agent) as (conn, state):
            self._require_local_head(state)
            self._authority(agent).freeze_for_transfer(conn)

    def accept(self, request: InboundRequest) -> DeliveryResult:
        with self._local_agent_transaction(request.agent) as (conn, _):
            result = self.stage_inbound(conn, request, target=request.agent)
        self.waker.wake(request.agent)
        return result

    def peer_inbound_receipt(
        self,
        request: InboundRequest,
        *,
        commit: bool,
        authorize: HostScopeCheck,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> DeliveryResult | None:
        transaction = self.local_turn_transaction(request.agent, write=commit, authorize=authorize)
        with transaction as (conn, _):
            if not commit:
                return sqlite_store.read_inbound_replay(conn, request)
            result = self.stage_inbound(conn, request, target=request.agent)
            if before_commit is not None and result.inserted:
                before_commit(conn)
        self.waker.wake(request.agent)
        return result

    @contextmanager
    def local_turn_transaction(
        self, agent: UUID, *, write: bool, authorize: HostScopeCheck | None = None
    ) -> Generator[tuple[Connection, AuthorityState]]:
        database = self._agent_database(agent)
        with self.node.commit_gate:
            trust = self.read_membership_snapshot()
            if not database.is_file():
                raise NotCurrentHostError(f"no committed local placement for agent {agent}")
            if not write:
                self.ensure_agent_migrated(database)
            transaction = (
                self._transaction(database)
                if write
                else read_transaction(database, timeout_s=self.node.timeout_s)
            )
            with transaction as conn:
                if write and not self.node.is_agent_migrated(database):
                    _ = migrate_agent_db(conn)
                    self._record_agent_migrated(database)
                state = self._authority(agent).read(conn)
                self._require_local_head(state)
                if authorize is not None:
                    authorize(trust, state)
                yield conn, state

    # meiva:note
    # One connection to an agent's `agent.db` for the schedule engine. It is the custody check
    # of `local_turn_transaction`: it raises unless this host holds the agent, and a write also
    # raises while the agent is frozen for transfer.
    @contextmanager
    def schedule_connection(self, agent: UUID, *, write: bool) -> Generator[Connection]:
        with self.local_turn_transaction(agent, write=write) as (conn, state):
            if write and state.status is AuthorityStatus.FROZEN:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            yield conn

    @contextmanager
    def local_history_snapshot(
        self, agent: UUID
    ) -> Generator[tuple[Connection, Path, tuple[PlacementLink, ...]]]:
        database = self._agent_database(agent)
        with self.node.commit_gate:
            _ = self.read_membership_snapshot()
            if not database.is_file():
                raise NotCurrentHostError(f"no committed placement for agent {agent}")
            self.ensure_agent_migrated(database)
            with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
                state, chain = self._authority(agent).read_placement_evidence(conn)
                if (
                    state.status is AuthorityStatus.DIRECTORY_ONLY
                    or not chain
                    or state.placement.host_node != self.node.local_node
                ):
                    raise NotCurrentHostError(f"agent {agent} is owned by another node")
                yield conn, database.parent, chain

    def stage_inbound(
        self, conn: Connection, request: InboundRequest, *, target: UUID
    ) -> DeliveryResult:
        state = self._authority(target).read(conn)
        self._require_local_head(state)
        facts = HostFacts(
            target,
            state.placement.generation,
            state.status,
            self.admit_inbound(request.principal, target),
        )
        generation = require_inbound_authority(request, facts=facts)
        receipt = sqlite_store.read_receipt(conn, target, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request, host_generation=generation)
        if not isinstance(decision, Insert):
            return DeliveryResult(decision.receipt, inserted=False)
        return DeliveryResult(
            sqlite_store.insert_inbound(
                conn, request, generation=generation, digest=decision.digest
            ),
            inserted=True,
        )

    def _require_local_head(self, state: AuthorityState) -> None:
        if (
            state.status not in {AuthorityStatus.ACTIVE, AuthorityStatus.FROZEN}
            or state.placement.host_node != self.node.local_node
        ):
            raise NotCurrentHostError(
                f"agent {state.placement.agent} is not active on this host; re-route"
            )

    @contextmanager
    def _local_agent_transaction(self, agent: UUID) -> Generator[tuple[Connection, AuthorityState]]:
        with self.node.commit_gate:
            _ = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                _ = migrate_agent_db(conn)
                yield conn, self._authority(agent).read(conn)

    def _read_trust(self) -> ClusterTrust:
        with self._transaction(self.node.node_database) as conn:
            return self._committed_trust(conn)

    def read_membership_snapshot(self) -> ClusterTrust:
        with read_transaction(self.node.node_database, timeout_s=self.node.timeout_s) as conn:
            return self._committed_trust(conn)

    def _committed_trust(self, conn: Connection) -> ClusterTrust:
        trust = self.node.membership.read(conn)
        if trust is None:
            raise NotCurrentHostError("signed node membership has not been installed")
        _ = trust.require_active(self.node.local_node)
        return trust

    def _agent_database(self, agent: UUID) -> Path:
        database = self.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    def _authority(self, agent: UUID) -> AgentAuthorityStore:
        return AgentAuthorityStore(
            self.node.membership.cluster_id, agent, local_node=self.node.local_node
        )

    def _transaction(self, database: Path) -> AbstractContextManager[Connection]:
        return write_transaction(database, darwin=self.node.darwin, timeout_s=self.node.timeout_s)
