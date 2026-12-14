from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox import sqlite_store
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
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    decide_inbound,
    machine_schedule_principal,
    require_inbound_authority,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.delivery.read_state import (
    PublicationAttention,
    PublicationFeedPage,
    PublicationReadState,
    apply_read_state,
    decode_read_state_command,
    initialize_read_state,
    read_publication_attention,
    read_publication_feed_page,
)
from base.agents.to_user.delivery.sqlite_store import (
    ensure_publication_schema,
    latest_publication_id,
)
from base.api_contracts.user_delivery import PublicationReadResult
from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
    authorize_agent_origin,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import PlacementLink, PlacementPrefix
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.publication_feed import (
    PublicationFeedRequest,
    verify_publication_feed_request,
)
from base.cluster.authority.peer_contract.publication_read_ack import (
    PublicationReadAck,
    sign_publication_read_ack,
    verify_publication_read_ack,
)
from base.cluster.authority.peer_contract.publication_read_ack import (
    PublicationReadAttempt as ExpectedPublicationReadAttempt,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    MembershipDocument,
    PeerRequest,
    authenticate_peer,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    user_origin_attempt_digest,
    verify_user_origin,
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
from base.db.sqlite.write import read_transaction, write_transaction

from .agent_message_wire import INBOX_ACCEPT, PeerInbound
from .owner_outbox import (
    PendingPublicationReadState,
    PublicationOutboxAttemptError,
    PublicationReadAttempt,
    QueuedPublicationReadState,
    enqueue_read_state,
    find_queued_intent,
    intent_is_settled,
    read_pending,
    record_attempt,
    settle_attempt,
    validate_publication_read_result,
)
from .owner_turn_types import OwnerScopeCheck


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
    admit_attention: Callable[[OriginPrincipal, UUID], bool] | None = None

    def append_membership(self, document: MembershipDocument) -> None:
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            self.node.membership.create_schema(conn)
            self.node.membership.append(conn, document)

    def enqueue_publication_read_state(
        self, proof: AuthorizedUserOrigin
    ) -> QueuedPublicationReadState:
        with self.node.commit_gate, self._transaction(self.node.node_database) as conn:
            trust = self._committed_trust(conn)
            verified = self._verify_local_outbox_origin(trust, proof)
            return enqueue_read_state(conn, verified)

    def record_publication_read_attempt(
        self, queue_id: int, proof: AuthorizedUserOrigin
    ) -> PublicationReadAttempt:
        with self.node.commit_gate:
            trust = self._read_trust()
            verified = self._verify_local_outbox_origin(trust, proof)
            request = verified.request
            target = request.target_agent
            database = self._agent_database(target)
            if not database.is_file():
                raise PublicationOutboxAttemptError("no committed route for the queued target")
            with self._transaction(database) as conn:
                placement = self._authority(target).read(conn).placement
            if (placement.owner_node, placement.generation) != (
                request.audience_node,
                request.routed_generation,
            ):
                raise PublicationOutboxAttemptError("outbox request does not use the current route")
            _ = trust.require_active(request.audience_node)
            digest = user_origin_attempt_digest(request)
            with self._transaction(self.node.node_database) as conn:
                return record_attempt(conn, queue_id, verified, request_digest=digest)

    def settle_publication_read_attempt(
        self, attempt: PublicationReadAttempt, ack: PublicationReadAck, result: bytes
    ) -> bool:
        with self.node.commit_gate:
            return self._settle_publication_read_attempt(attempt, ack, result)

    def _settle_publication_read_attempt(
        self, attempt: PublicationReadAttempt, ack: PublicationReadAck, result: bytes
    ) -> bool:
        with self._transaction(self.node.node_database) as conn:
            trust = self._committed_trust(conn)
            _ = trust.require_user_read_state_ingress(self.node.local_node)
            expected = ExpectedPublicationReadAttempt(
                self.node.local_node,
                attempt.owner_node,
                attempt.target_agent,
                attempt.owner_generation,
                attempt.request_digest,
            )
            verified = verify_publication_read_ack(trust, ack, expected=expected, result=result)
            validate_publication_read_result(verified.result)
            return settle_attempt(
                conn,
                attempt,
                cluster_id=trust.cluster_id,
                ingress_node=self.node.local_node,
                verified_ack_digest=body_digest(
                    verified.ack.signing_bytes() + verified.ack.signature
                ),
            )

    def _verify_local_outbox_origin(
        self, trust: ClusterTrust, proof: AuthorizedUserOrigin
    ) -> AuthorizedUserOrigin:
        request = proof.request
        if request.ingress_node != self.node.local_node:
            raise UserOriginScopeError("outbox commands must originate at this node")
        return verify_user_origin(
            trust,
            request,
            local_node=request.audience_node,
            target_agent=request.target_agent,
            action=request.action,
            body=proof.body,
        )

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

    def read_roster_placements(self, agents: Sequence[UUID]) -> Generator[PlacementPrefix]:
        if not agents:
            return
        _ = self.read_membership_snapshot()
        for agent in agents:
            try:
                database = self._agent_database(agent)
                if not database.is_file():
                    continue
                with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
                    placement = self._authority(agent).read(conn).placement
            except (OSError, SQLiteError, ValueError):
                continue
            if placement.owner_node == self.node.local_node:
                yield placement

    def update_publication_read_state(
        self,
        target: UUID,
        request: UserOriginRequest,
        body: bytes,
        *,
        action: ReadStateAction,
    ) -> PublicationReadState:
        committed, _ = self._commit_publication_read_state(target, request, body, action=action)
        return committed

    def commit_publication_read_delivery(
        self,
        target: UUID,
        request: UserOriginRequest,
        body: bytes,
        *,
        action: ReadStateAction,
        sign: Callable[[bytes], bytes],
    ) -> tuple[PublicationReadAck, bytes]:
        committed, proof = self._commit_publication_read_state(target, request, body, action=action)
        return _sign_committed_publication_read_state(proof, committed, sign=sign)

    def apply_local_publication_read_state(
        self, proof: AuthorizedUserOrigin, *, sign: Callable[[bytes], bytes]
    ) -> PublicationReadState | QueuedPublicationReadState:
        request = proof.request
        if request.ingress_node != self.node.local_node:
            raise UserOriginScopeError("local publication ingress is not this node")
        with self.node.commit_gate:
            with (
                self._authorized_publication_write(
                    request.target_agent, request, proof.body, action=request.action
                ) as (conn, verified),
                self._transaction(self.node.node_database) as node_db,
            ):
                queued = find_queued_intent(node_db, verified)
                if queued is not None:
                    if not intent_is_settled(node_db, queued):
                        return queued
                    receipt = conn.execute(
                        """
                        SELECT 1 FROM publication_read_receipts
                        WHERE principal = ? AND operation_key = ?
                        """,
                        (verified.principal, request.operation_key),
                    )
                    if receipt.fetchone() is None:
                        raise PublicationOutboxAttemptError(
                            "settled publication intent has no owner receipt"
                        )
                    return self._apply_verified_publication_read_state(conn, verified)
                committed = self._apply_verified_publication_read_state(conn, verified)
                queued = enqueue_read_state(node_db, verified)
                attempt = record_attempt(
                    node_db,
                    queued.queue_id,
                    verified,
                    request_digest=user_origin_attempt_digest(request),
                )
            ack, result = _sign_committed_publication_read_state(verified, committed, sign=sign)
            if not self._settle_publication_read_attempt(attempt, ack, result):
                raise PublicationOutboxAttemptError("local publication intent could not settle")
            return committed

    def _commit_publication_read_state(
        self,
        target: UUID,
        request: UserOriginRequest,
        body: bytes,
        *,
        action: ReadStateAction,
    ) -> tuple[PublicationReadState, AuthorizedUserOrigin]:
        with (
            self.node.commit_gate,
            self._authorized_publication_write(target, request, body, action=action) as (
                conn,
                verified,
            ),
        ):
            committed = self._apply_verified_publication_read_state(conn, verified)
        return committed, verified

    def _apply_verified_publication_read_state(
        self, conn: Connection, verified: AuthorizedUserOrigin
    ) -> PublicationReadState:
        return apply_read_state(
            conn,
            decode_read_state_command(verified.body),
            principal=verified.principal,
            operation_key=verified.request.operation_key,
            latest_delivery_id=latest_publication_id,
        )

    @contextmanager
    def _authorized_publication_write(
        self,
        target: UUID,
        request: UserOriginRequest,
        body: bytes,
        *,
        action: ReadStateAction,
    ) -> Generator[tuple[Connection, AuthorizedUserOrigin]]:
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
            yield conn, verified

    def read_publication_page(
        self,
        target: UUID,
        request: PublicationFeedRequest,
        query_body: bytes,
        *,
        authenticated_ingress_node: str | None,
    ) -> PublicationFeedPage:
        with self.node.commit_gate:
            with read_transaction(
                self.node.node_database, timeout_s=self.node.timeout_s
            ) as node_db:
                trust = self._committed_trust(node_db)
                verified = verify_publication_feed_request(
                    trust,
                    request,
                    query_body,
                    local_node=self.node.local_node,
                    target_agent=target,
                    authenticated_ingress_node=authenticated_ingress_node,
                )
            with self._publication_snapshot(target, verified.request.routed_generation) as conn:
                query = verified.query
                return read_publication_feed_page(
                    conn,
                    pending=query.pending,
                    after_id=query.after_id,
                    limit=query.limit,
                    newest=query.newest,
                )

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
            raise NotCurrentOwnerError(f"no committed local placement for agent {target}")
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            state = self._authority(target).read(conn)
            self._require_local_head(state)
            committed = state.placement.generation
            if expected_generation < committed:
                raise StaleOwnerRouteError(expected_generation, committed)
            if expected_generation > committed:
                raise UnprovenFutureRouteError(expected_generation, committed)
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
                raise NotCurrentOwnerError("approved schedule target has no local Agent database")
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
        with read_transaction(database, timeout_s=node.timeout_s) as conn:
            if isinstance(owner, UUID):
                state = self._authority(owner).read(conn)
                self._require_local_head(state)
                if not state.writable or state.placement.generation != generation:
                    raise NotCurrentOwnerError("schedule caller has lost local Agent authority")
                principal = OriginPrincipal(f"agent:{owner}")
            else:
                if owner != node.local_node or generation != 0:
                    raise NotCurrentOwnerError("schedule caller is outside its original machine")
                MachineScheduleScope(trust.cluster_id, owner).require(conn)
                principal = machine_schedule_principal(owner)
            claim = read_occurrence(conn, slot)
            if claim != OccurrenceRecord(slot, OccurrenceState.CLAIMED, generation):
                raise NotCurrentOwnerError("schedule caller no longer has its claimed slot")
        return principal

    @contextmanager
    def local_turn_transaction(
        self, agent: UUID, *, write: bool, authorize: OwnerScopeCheck | None = None
    ) -> Generator[tuple[Connection, AuthorityState]]:
        database = self._agent_database(agent)
        with self.node.commit_gate:
            trust = self.read_membership_snapshot()
            if not database.is_file():
                raise NotCurrentOwnerError(f"no committed local placement for agent {agent}")
            transaction = (
                self._transaction(database)
                if write
                else read_transaction(database, timeout_s=self.node.timeout_s)
            )
            with transaction as conn:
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
                raise NotCurrentOwnerError(f"no committed placement for agent {agent}")
            with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
                state, chain = self._authority(agent).read_placement_evidence(conn)
                if (
                    state.status is AuthorityStatus.DIRECTORY_ONLY
                    or not chain
                    or state.placement.owner_node != self.node.local_node
                ):
                    raise NotCurrentOwnerError(f"agent {agent} is owned by another node")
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
        return _AgentOccurrences(self, parse_agent_uuid(agent), settle_while_frozen)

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
            if not custody.is_owner:
                raise NotCurrentOwnerError(f"agent {agent} has no active owner here; re-route")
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
            if not custody.is_owner:
                decision = TransitionDecision(
                    admitted=False, reason=TransitionRejectionReason.NOT_OWNER, next_record=None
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
                    is_owner=True, frozen=False, owner_generation=custody.owner_generation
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
        facts = OwnerFacts(
            target,
            state.placement.generation,
            state.status,
            self.admit_inbound(request.principal, target),
        )
        generation = require_inbound_authority(request, facts=facts)
        receipt = sqlite_store.read_receipt(conn, target, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request, owner_generation=generation)
        if not isinstance(decision, Insert):
            return DeliveryResult(decision.receipt, inserted=False)
        return DeliveryResult(
            sqlite_store.insert_inbound(
                conn, request, generation=generation, digest=decision.digest
            ),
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
            state.status not in {AuthorityStatus.ACTIVE, AuthorityStatus.FROZEN}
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

    def read_membership_snapshot(self) -> ClusterTrust:
        with read_transaction(self.node.node_database, timeout_s=self.node.timeout_s) as conn:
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


def _sign_committed_publication_read_state(
    proof: AuthorizedUserOrigin,
    committed: PublicationReadState,
    *,
    sign: Callable[[bytes], bytes],
) -> tuple[PublicationReadAck, bytes]:
    revision = committed.manual_unread_revision
    result = (
        PublicationReadResult(
            seen_id=committed.seen_id,
            manual_unread_revision=None if revision is None else str(revision),
        )
        .model_dump_json()
        .encode("utf-8")
    )
    return sign_publication_read_ack(proof, result, sign=sign), result


@dataclass(frozen=True, slots=True)
class _AgentOccurrences:
    writer: OwnerLocalWrites
    agent: UUID
    settle_while_frozen: bool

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
            self.agent,
            key,
            transition,
            expected_generation=expected_generation,
            settle_while_frozen=self.settle_while_frozen,
        )
