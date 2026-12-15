from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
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
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleHostRouteError,
    UnprovenFutureHostError,
    decide_inbound,
    machine_schedule_principal,
    require_inbound_authority,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.delivery.read_state import (
    PublicationAttention,
    initialize_read_state,
    read_publication_attention,
)
from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema
from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
    authorize_agent_origin,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import PlacementLink, PlacementPrefix
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    MembershipDocument,
    PeerRequest,
    authenticate_peer,
)
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionDecision,
    TransitionRejectionReason,
    TransitionStoreResult,
)
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    claim_occurrence,
    install_occurrence_schema,
    read_occurrence,
    transition_occurrence,
)
from base.db.sqlite.agent_migration import ensure_agent_db_migrated, migrate_agent_db
from base.db.sqlite.write import read_transaction, write_transaction

from .agent_message_wire import INBOX_ACCEPT, PeerInbound
from .owner_turn_types import OwnerScopeCheck

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OwnerLocalNode:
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


@dataclass(frozen=True, slots=True)
class OwnerLocalWrites:
    node: OwnerLocalNode
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    admit_attention: Callable[[OriginPrincipal, UUID], bool] | None = None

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
        self.ensure_agent_migrated(database)
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            state, chain = self._authority(target).read_placement_evidence(conn)
        if state.placement.host_node is None:
            raise NotCurrentHostError(f"no known placement for agent {target}")
        return state.placement, chain

    def read_roster_placements(self, agents: Sequence[UUID]) -> Generator[PlacementPrefix]:
        yield from self.read_roster_snapshots(agents, lambda _agent, _conn, state: state.placement)

    def read_roster_snapshots[Row](
        self,
        agents: Sequence[UUID],
        project: Callable[[UUID, Connection, AuthorityState], Row | None],
        *,
        membership_verified: bool = False,
    ) -> Generator[Row]:
        if not agents:
            return
        if not membership_verified:
            _ = self.read_membership_snapshot()
        for agent in agents:
            try:
                database = self._agent_database(agent)
                if not database.is_file():
                    continue
                self.ensure_agent_migrated(database)
                with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
                    state = self._authority(agent).read(conn)
                    if state.placement.host_node != self.node.local_node:
                        continue
                    row = project(agent, conn, state)
            except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
                _log.debug(
                    "Roster snapshot unavailable for agent %s: %s", agent, type(error).__name__
                )
                continue
            if row is not None:
                yield row

    def read_roster_publication_attention(
        self, target: UUID, expected_generation: int, *, principal: OriginPrincipal
    ) -> PublicationAttention:
        with self.node.commit_gate:
            with read_transaction(self.node.node_database, timeout_s=self.node.timeout_s) as conn:
                _ = self._committed_trust(conn)
            if self.admit_attention is None or not self.admit_attention(principal, target):
                raise PrincipalNotAuthorizedError(principal.value)
            with self._publication_snapshot(target, expected_generation) as conn:
                return read_publication_attention(conn)

    @contextmanager
    def _publication_snapshot(
        self, target: UUID, expected_generation: int
    ) -> Generator[Connection]:
        if type(expected_generation) is not int or expected_generation < 0:
            raise ValueError("expected publication generation must be a nonnegative integer")
        database = self._agent_database(target)
        if not database.is_file():
            raise NotCurrentHostError(f"no committed local placement for agent {target}")
        self.ensure_agent_migrated(database)
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            state = self._authority(target).read(conn)
            self._require_local_head(state)
            committed = state.placement.generation
            if expected_generation < committed:
                raise StaleHostRouteError(expected_generation, committed)
            if expected_generation > committed:
                raise UnprovenFutureHostError(expected_generation, committed)
            yield conn

    def activate(self, agent: UUID, chain: Sequence[PlacementLink]) -> None:
        with self.node.commit_gate:
            trust = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                authority = self._authority(agent)
                authority.create_schema(conn)
                authority.activate(conn, trust=trust, chain=chain)
                sqlite_store.install_inbox_schema(conn)
                install_occurrence_schema(conn)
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
        authorize: OwnerScopeCheck,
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

    def accept_local_schedule_message(
        self,
        owner: UUID | str,
        slot: OccurrenceKey,
        generation: int,
        target: UUID,
        key: OperationKey,
        content: str,
    ) -> DeliveryResult:
        with self.node.commit_gate:
            trust = self._read_trust()
            principal = self._require_schedule_sender(owner, slot, generation, trust)
            database = self._agent_database(target)
            if not database.is_file():
                raise NotCurrentHostError("approved schedule target has no local Agent database")
            with self._transaction(database) as conn:
                state = self._authority(target).read(conn)
                self._require_local_head(state)
                request = InboundRequest(
                    target, state.placement.generation, principal, key, "chat", content
                )
                result = self.stage_inbound(conn, request, target=target)
        self.waker.wake(target)
        return result

    def _require_schedule_sender(
        self, owner: UUID | str, slot: OccurrenceKey, generation: int, trust: ClusterTrust
    ) -> OriginPrincipal:
        node = self.node
        database = self._agent_database(owner) if isinstance(owner, UUID) else node.node_database
        if isinstance(owner, UUID):
            self.ensure_agent_migrated(database)
        with read_transaction(database, timeout_s=node.timeout_s) as conn:
            if isinstance(owner, UUID):
                state = self._authority(owner).read(conn)
                self._require_local_head(state)
                if not state.writable or state.placement.generation != generation:
                    raise NotCurrentHostError("schedule caller has lost local Agent authority")
                principal = OriginPrincipal(f"agent:{owner}")
            else:
                if owner != node.local_node or generation != 0:
                    raise NotCurrentHostError("schedule caller is outside its original machine")
                MachineScheduleScope(trust.cluster_id, owner).require(conn)
                principal = machine_schedule_principal(owner)
            claim = read_occurrence(conn, slot)
            if claim != OccurrenceRecord(slot, OccurrenceState.CLAIMED, generation):
                raise NotCurrentHostError("schedule caller no longer has its claimed slot")
        return principal

    @contextmanager
    def local_turn_transaction(
        self, agent: UUID, *, write: bool, authorize: OwnerScopeCheck | None = None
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

    def accept_peer(self, target: UUID, envelope: PeerRequest, body: bytes) -> DeliveryResult:
        with self.node.commit_gate:
            trust = self._read_trust()
            peer = authenticate_peer(
                trust,
                envelope,
                audience_node=self.node.local_node,
                action=INBOX_ACCEPT,
                body=body,
            )
            with self._transaction(self._agent_database(peer.agent)) as source:
                held = self._authority(peer.agent).read(source)
            origin = authorize_agent_origin(trust, peer, local_node=self.node.local_node, held=held)
            inbound = PeerInbound.model_validate_json(origin.peer.body)
            request = inbound.inbound(OriginPrincipal(origin.principal))
            with self._transaction(self._agent_database(target)) as conn:
                result = self.stage_inbound(conn, request, target=target)
        self.waker.wake(request.agent)
        return result

    def occurrence_store(
        self, agent: UUID, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort:
        agent = parse_agent_uuid(agent)
        return _AgentOccurrences(
            partial(self._read_occurrence, agent),
            partial(self.claim_occurrence, agent),
            partial(self.transition_occurrence, agent, settle_while_frozen=settle_while_frozen),
        )

    @contextmanager
    def schedule_transaction(
        self, agent: UUID, *, write: bool
    ) -> Generator[tuple[Connection, CustodyGate]]:
        with self.local_turn_transaction(agent, write=write) as (conn, state):
            yield conn, self._custody(state)

    def schedule_state(self, agent: UUID) -> Path:
        directory = self._agent_database(agent).parent / "schedule-runs"
        if directory.resolve() != directory:
            raise ValueError("schedule evidence directory must belong to the owner database")
        return directory

    def _read_occurrence(self, agent: UUID, key: OccurrenceKey) -> OccurrenceRecord | None:
        with self._local_agent_transaction(agent) as (conn, state):
            custody = self._custody(state)
            if not custody.is_host:
                raise NotCurrentHostError(f"agent {agent} has no active owner here; re-route")
            if custody.frozen:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            return read_occurrence(conn, key)

    def claim_occurrence(self, agent: UUID, key: OccurrenceKey) -> ClaimStoreResult:
        with self._local_agent_transaction(agent) as (conn, state):
            return claim_occurrence(conn, key, self._custody(state))

    def start_occurrence[Run](
        self,
        agent: UUID,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]:
        with self.node.commit_gate:
            _ = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                state = self._authority(agent).read(conn)
                claim = claim_occurrence(conn, key, self._custody(state), admitted_at=admitted_at)
            if not claim.inserted or claim.record is None:
                return claim, None
            return claim, start(claim.record)

    def transition_occurrence(
        self,
        agent: UUID,
        key: OccurrenceKey,
        transition: OccurrenceTransition,
        *,
        expected_generation: int,
        settle_while_frozen: bool = False,
    ) -> TransitionStoreResult:
        with self._local_agent_transaction(agent) as (conn, state):
            custody = self._custody(state)
            if not custody.is_host:
                decision = TransitionDecision(
                    admitted=False, reason=TransitionRejectionReason.NOT_HOST, next_record=None
                )
                return TransitionStoreResult(decision, None, transitioned=False)
            if custody.frozen and not settle_while_frozen:
                decision = TransitionDecision(
                    admitted=False, reason=TransitionRejectionReason.FROZEN, next_record=None
                )
                return TransitionStoreResult(decision, None, transitioned=False)
            current = read_occurrence(conn, key)
            if current is None:
                raise KeyError(key)
            if custody.frozen and current.state is OccurrenceState.CLAIMED:
                custody = CustodyGate(
                    is_host=True, frozen=False, host_generation=custody.host_generation
                )
            return transition_occurrence(
                conn,
                current,
                OccurrenceTransition(transition),
                custody,
                expected_generation=expected_generation,
            )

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

    def _custody(self, state: AuthorityState) -> CustodyGate:
        is_owner = state.placement.host_node == self.node.local_node and state.status in {
            AuthorityStatus.ACTIVE,
            AuthorityStatus.FROZEN,
        }
        return CustodyGate(
            is_owner, state.status is AuthorityStatus.FROZEN, max(0, state.placement.generation)
        )

    def _require_local_head(self, state: AuthorityState) -> None:
        if (
            state.status not in {AuthorityStatus.ACTIVE, AuthorityStatus.FROZEN}
            or state.placement.host_node != self.node.local_node
        ):
            raise NotCurrentHostError(
                f"agent {state.placement.agent} has no active owner here; re-route"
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


@dataclass(frozen=True, slots=True)
class _AgentOccurrences:
    read_occurrence: partial[OccurrenceRecord | None]
    claim_occurrence: partial[ClaimStoreResult]
    transition_occurrence: partial[TransitionStoreResult]
