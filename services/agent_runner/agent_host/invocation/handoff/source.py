from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from base.agents.inbox.owner_write import OperationKey
from base.agents.runtime_events.owner_provider_writer import provider_writer_pending
from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.placement import PlacementLink
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.db.sqlite.write import backup_to

from .evidence import (
    HandoffAck,
    HandoffCut,
    HandoffError,
    HandoffOffer,
    SignHandoff,
    sign_offer,
    unsigned_grant,
    verify_ack,
    verify_offer,
)
from .files import HandoffTrees, database_digest, flush_database, temporary_database
from .journal import install_journal, read_intent, record_intent, record_offer, require_intent
from .state import HandoffDatabase, HandoffNode


@dataclass(frozen=True, slots=True)
class HandoffSource:
    node: HandoffNode
    sign: SignHandoff

    def freeze(self, agent: UUID, operation_key: str, target_node: str) -> None:
        _ = OperationKey(operation_key)
        if self.node.local_node == target_node:
            raise HandoffError("handoff requires a different target node")

        with self.node.locked_agent(agent) as (trust, database, authority):
            _ = trust.require_active(target_node)
            with database.write() as conn:
                state = authority.read(conn)
                _require_transferable(state)
                install_journal(conn)
                intent = read_intent(conn, operation_key)
                if intent is not None:
                    if intent.target != target_node:
                        raise HandoffError(
                            "handoff operation key is already bound to another target"
                        )
                    return
                authority.freeze_for_transfer(conn)
                record_intent(
                    conn,
                    generation=state.placement.generation,
                    operation_key=operation_key,
                    target=target_node,
                )

    def export(
        self,
        agent: UUID,
        operation_key: str,
        *,
        drained: Callable[[UUID], bool],
        trees: HandoffTrees,
    ) -> tuple[HandoffOffer, Path]:
        with self.node.locked_agent(agent) as (trust, database, authority):
            with database.read() as conn:
                _require_transferable(authority.read(conn))
                intent = require_intent(conn, operation_key)
            snapshot = database.outgoing_snapshot(intent.generation)
            if intent.offer is not None:
                verify_offer(trust, intent.offer)
                if database_digest(snapshot) != intent.offer.cut.database:
                    raise HandoffError("durable source snapshot is missing or has changed")
                flush_database(snapshot, darwin=self.node.darwin)
                return intent.offer, snapshot

        if not drained(agent):
            raise HandoffError("frozen agent still has running work")
        with self.node.locked_agent(agent) as (trust, database, authority):
            return self._seal(trust, database, authority, agent, operation_key, trees)

    def _seal(
        self,
        trust: ClusterTrust,
        database: HandoffDatabase,
        authority: AgentAuthorityStore,
        agent: UUID,
        operation_key: str,
        trees: HandoffTrees,
    ) -> tuple[HandoffOffer, Path]:
        with database.read() as conn:
            intent = require_intent(conn, operation_key)
            state, chain = authority.read_placement_evidence(conn)
            _require_transferable(state)
            snapshot = database.outgoing_snapshot(intent.generation)
            if intent.offer is not None:
                verify_offer(trust, intent.offer)
                if database_digest(snapshot) != intent.offer.cut.database:
                    raise HandoffError("durable source snapshot is missing or has changed")
                return intent.offer, snapshot
            _require_fence(state, self.node.local_node, intent.generation)
            if provider_writer_pending(conn):
                raise HandoffError("frozen agent still has an unretired provider writer")
            workspace, provider = trees.fingerprints(
                agent_state_dir=self.node.agent_state_dir, durable=False, darwin=self.node.darwin
            )
            with temporary_database(snapshot.parent) as tmp:
                backup_to(conn, tmp, darwin=self.node.darwin, timeout_s=self.node.timeout_s)
                _ = tmp.replace(snapshot)
            flush_database(snapshot, darwin=self.node.darwin)
            cut = HandoffCut(
                cluster=trust.cluster_id,
                agent=agent,
                source=self.node.local_node,
                target=intent.target,
                generation=intent.generation,
                placement=chain[-1].digest(),
                operation_key=operation_key,
                database=database_digest(snapshot),
                workspace=workspace,
                provider=provider,
            )
        offer = sign_offer(trust, cut, self.sign)
        with database.write() as conn:
            record_offer(conn, offer)
        return offer, snapshot

    def grant(self, offer: HandoffOffer, ack: HandoffAck) -> PlacementLink:
        cut = offer.cut
        if cut.source != self.node.local_node:
            raise HandoffError("handoff grant must come from the source node")
        with self.node.locked_agent(cut.agent) as (trust, database, authority):
            verify_offer(trust, offer)
            verify_ack(trust, offer, ack)
            with database.write() as conn:
                intent = require_intent(conn, cut.operation_key)
                if intent.offer != offer:
                    raise HandoffError("handoff offer differs from the durable source cut")
                state, chain = authority.read_placement_evidence(conn)
                _require_transferable(state)
                unsigned = unsigned_grant(cut)
                if state.placement.generation > cut.generation:
                    committed = chain[unsigned.generation]
                    if replace(committed, signature=b"") != unsigned:
                        raise HandoffError("source committed another grant for this generation")
                    return committed
                _require_fence(state, cut.source, cut.generation)
                link = replace(unsigned, signature=self.sign(unsigned.signing_bytes()))
                authority.observe(conn, trust=trust, chain=(*chain, link))
            return link


def _require_transferable(state: AuthorityState) -> None:
    if state.status is AuthorityStatus.DIRECTORY_ONLY:
        raise HandoffError("directory-only Agent cannot transfer")


def _require_fence(state: AuthorityState, source: str, generation: int) -> None:
    if (
        state.status is not AuthorityStatus.FROZEN
        or state.placement.owner_node != source
        or state.placement.generation != generation
    ):
        raise HandoffError("handoff requires the matching frozen source generation")
