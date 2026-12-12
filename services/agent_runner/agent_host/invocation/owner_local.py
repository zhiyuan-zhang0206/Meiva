from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    DeliveryResult,
    InboundRequest,
    Insert,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
    OwnerFacts,
    OwnerWake,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    decide_inbound,
    require_inbound_authority,
)
from base.agents.inbox.sqlite_store import insert_inbound, install_inbox_schema, read_receipt
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.delivery.read_state import (
    PublicationReadState,
    apply_read_state,
    decode_read_state_command,
    initialize_read_state,
)
from base.agents.to_user.delivery.sqlite_store import (
    ensure_publication_schema,
    latest_publication_id,
)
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
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    verify_user_origin,
)
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionDecision,
    TransitionRejectionReason,
    TransitionStoreResult,
    evaluate_claim,
    evaluate_transition,
)
from base.daemon.schedules.sqlite_store import (
    insert_occurrence,
    install_occurrence_schema,
    read_occurrence,
    update_occurrence,
)
from base.db.sqlite.write import write_transaction

from .owner_outbox import (
    PendingPublicationReadState,
    QueuedPublicationReadState,
    enqueue_read_state,
    read_pending,
)


class _PeerInbound(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent: str
    routed_generation: int
    operation_key: str
    kind: str
    content: str
    payload_json: str | None = None


@dataclass(frozen=True, slots=True)
class OwnerLocalNode:
    agent_state_dir: Path
    node_database: Path
    membership: MembershipLog
    local_node: str
    darwin: bool
    timeout_s: float
    commit_gate: AbstractContextManager[object]


@dataclass(frozen=True, slots=True)
class OwnerLocalWrites:
    node: OwnerLocalNode
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: OwnerWake

    def append_membership(self, document: MembershipDocument) -> None:
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            self.node.membership.create_schema(conn)
            self.node.membership.append(conn, document)

    def enqueue_publication_read_state(
        self, proof: AuthorizedUserOrigin
    ) -> QueuedPublicationReadState:
        request = proof.request
        if request.ingress_node != self.node.local_node:
            raise UserOriginScopeError("outbox commands must originate at this node")
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            trust = self._committed_trust(conn)
            verified = verify_user_origin(
                trust,
                request,
                local_node=request.audience_node,
                target_agent=request.target_agent,
                action=request.action,
                body=proof.body,
            )
            return enqueue_read_state(conn, verified)

    def pending_publication_read_state(
        self, *, after_id: int = 0, limit: int
    ) -> list[PendingPublicationReadState]:
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            trust = self._committed_trust(conn)
            _ = trust.require_user_read_state_ingress(self.node.local_node)
            return read_pending(
                conn,
                cluster_id=trust.cluster_id,
                ingress_node=self.node.local_node,
                after_id=after_id,
                limit=limit,
            )

    def read_route_snapshot(
        self, target: UUID
    ) -> tuple[ClusterTrust, PlacementPrefix, tuple[PlacementLink, ...]]:
        with self.node.commit_gate:
            trust = self._read_trust()
            database = self._agent_database(target)
            if not database.is_file():
                raise NotCurrentOwnerError(f"no known placement for agent {target}")
            with self._transaction(database) as conn:
                state, chain = self._authority(target).read_placement_evidence(conn)
            if state.placement.owner_node is None:
                raise NotCurrentOwnerError(f"no known placement for agent {target}")
            return trust, state.placement, chain

    def update_publication_read_state(
        self,
        target: UUID,
        request: UserOriginRequest,
        body: bytes,
        *,
        action: ReadStateAction,
    ) -> PublicationReadState:
        with self.node.commit_gate:
            trust = self._read_trust()
            verified = verify_user_origin(
                trust,
                request,
                local_node=self.node.local_node,
                target_agent=target,
                action=action,
                body=body,
            )
            database = self._agent_database(target)
            if not database.is_file():
                raise NotCurrentOwnerError(f"no active local owner for agent {target}")
            with self._transaction(database) as conn:
                state = self._authority(target).read(conn)
                self._require_local_head(state)
                if state.status is AuthorityStatus.FROZEN:
                    raise AgentFrozenError(f"agent {target} is frozen for transfer; retry later")
                if not state.writable:
                    raise NotCurrentOwnerError(f"no active local owner for agent {target}")
                current = state.placement.generation
                routed = verified.request.routed_generation
                if routed < current:
                    raise StaleOwnerRouteError(routed, current)
                if routed > current:
                    raise UnprovenFutureRouteError(routed, current)
                return apply_read_state(
                    conn,
                    decode_read_state_command(verified.body),
                    principal=verified.principal,
                    operation_key=verified.request.operation_key,
                    latest_delivery_id=latest_publication_id,
                )

    def activate(self, agent: UUID, chain: Sequence[PlacementLink]) -> None:
        with self.node.commit_gate:
            trust = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                authority = self._authority(agent)
                authority.create_schema(conn)
                authority.activate(conn, trust=trust, chain=chain)
                install_inbox_schema(conn)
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

    def accept_peer(self, target: UUID, envelope: PeerRequest, body: bytes) -> DeliveryResult:
        with self.node.commit_gate:
            trust = self._read_trust()
            peer = authenticate_peer(
                trust,
                envelope,
                audience_node=self.node.local_node,
                action="inbox.accept",
                body=body,
            )
            with self._transaction(self._agent_database(peer.agent)) as source:
                held = self._authority(peer.agent).read(source).placement
            origin = authorize_agent_origin(trust, peer, local_node=self.node.local_node, held=held)
            inbound = _PeerInbound.model_validate_json(origin.peer.body)
            request = InboundRequest(
                parse_agent_uuid(inbound.agent),
                inbound.routed_generation,
                OriginPrincipal(origin.principal),
                OperationKey(inbound.operation_key),
                inbound.kind,
                inbound.content,
                inbound.payload_json,
            )
            with self._transaction(self._agent_database(target)) as conn:
                result = self._accept(conn, request, target=target)
        self.waker.wake(request.agent)
        return result

    def occurrence_store(self, agent: UUID) -> OccurrenceStorePort:
        return _AgentOccurrences(self, parse_agent_uuid(agent))

    def _read_occurrence(self, agent: UUID, key: OccurrenceKey) -> OccurrenceRecord | None:
        with self._local_agent_transaction(agent) as (conn, state):
            custody = self._custody(state)
            if not custody.is_owner:
                raise NotCurrentOwnerError(f"agent {agent} has no active owner here; re-route")
            if custody.frozen:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            return read_occurrence(conn, key)

    def claim_occurrence(self, agent: UUID, key: OccurrenceKey) -> ClaimStoreResult:
        with self._local_agent_transaction(agent) as (conn, state):
            return self._claim_occurrence(conn, key, self._custody(state))

    def start_occurrence[Run](
        self, agent: UUID, key: OccurrenceKey, *, start: Callable[[OccurrenceRecord], Run]
    ) -> tuple[ClaimStoreResult, Run | None]:
        with self.node.commit_gate:
            _ = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                state = self._authority(agent).read(conn)
                claim = self._claim_occurrence(conn, key, self._custody(state))
            if not claim.inserted or claim.record is None:
                return claim, None
            return claim, start(claim.record)

    def _claim_occurrence(
        self, conn: Connection, key: OccurrenceKey, custody: CustodyGate
    ) -> ClaimStoreResult:
        if not custody.is_owner or custody.frozen:
            return ClaimStoreResult(evaluate_claim(key, None, custody), None, inserted=False)
        current = read_occurrence(conn, key)
        decision = evaluate_claim(key, current, custody)
        if decision.next_record is None:
            return ClaimStoreResult(decision, current, inserted=False)
        insert_occurrence(conn, decision.next_record)
        return ClaimStoreResult(decision, decision.next_record, inserted=True)

    def transition_occurrence(
        self,
        agent: UUID,
        key: OccurrenceKey,
        transition: OccurrenceTransition,
        *,
        expected_generation: int,
    ) -> TransitionStoreResult:
        with self._local_agent_transaction(agent) as (conn, state):
            custody = self._custody(state)
            if not custody.is_owner:
                decision = TransitionDecision(
                    admitted=False, reason=TransitionRejectionReason.NOT_OWNER, next_record=None
                )
                return TransitionStoreResult(decision, None, transitioned=False)
            if custody.frozen:
                decision = TransitionDecision(
                    admitted=False, reason=TransitionRejectionReason.FROZEN, next_record=None
                )
                return TransitionStoreResult(decision, None, transitioned=False)
            current = read_occurrence(conn, key)
            if current is None:
                raise KeyError(key)
            decision = evaluate_transition(
                current,
                OccurrenceTransition(transition),
                custody,
                expected_generation=expected_generation,
            )
            if decision.next_record is None:
                return TransitionStoreResult(decision, current, transitioned=False)
            update_occurrence(conn, decision.next_record)
            return TransitionStoreResult(decision, decision.next_record, transitioned=True)

    def _accept(self, conn: Connection, request: InboundRequest, *, target: UUID) -> DeliveryResult:
        state = self._authority(target).read(conn)
        self._require_local_head(state)
        facts = OwnerFacts(
            target,
            state.placement.generation,
            state.status,
            self.admit_inbound(request.principal, target),
        )
        generation = require_inbound_authority(request, facts=facts)
        receipt = read_receipt(conn, target, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request, owner_generation=generation)
        if not isinstance(decision, Insert):
            return DeliveryResult(decision.receipt, inserted=False)
        return DeliveryResult(
            insert_inbound(conn, request, generation=generation, digest=decision.digest),
            inserted=True,
        )

    def _custody(self, state: AuthorityState) -> CustodyGate:
        is_owner = state.placement.owner_node == self.node.local_node and state.status in {
            AuthorityStatus.ACTIVE,
            AuthorityStatus.FROZEN,
        }
        return CustodyGate(
            is_owner, state.status is AuthorityStatus.FROZEN, max(0, state.placement.generation)
        )

    def _require_local_head(self, state: AuthorityState) -> None:
        if (
            state.status is AuthorityStatus.RELINQUISHED
            or state.placement.owner_node != self.node.local_node
        ):
            raise NotCurrentOwnerError(
                f"agent {state.placement.agent} has no active owner here; re-route"
            )

    @contextmanager
    def _local_agent_transaction(self, agent: UUID) -> Generator[tuple[Connection, AuthorityState]]:
        with self.node.commit_gate:
            _ = self._read_trust()
            with self._transaction(self._agent_database(agent)) as conn:
                yield conn, self._authority(agent).read(conn)

    def _read_trust(self) -> ClusterTrust:
        with self._transaction(self.node.node_database) as conn:
            return self._committed_trust(conn)

    def _committed_trust(self, conn: Connection) -> ClusterTrust:
        trust = self.node.membership.read(conn)
        if trust is None:
            raise NotCurrentOwnerError("signed node membership has not been installed")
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
    writer: OwnerLocalWrites
    agent: UUID

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        return self.writer._read_occurrence(self.agent, key)

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        return self.writer.claim_occurrence(self.agent, key)

    def transition_occurrence(
        self,
        key: OccurrenceKey,
        transition: OccurrenceTransition,
        *,
        expected_generation: int,
    ) -> TransitionStoreResult:
        return self.writer.transition_occurrence(
            self.agent, key, transition, expected_generation=expected_generation
        )
