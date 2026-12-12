import logging
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import PlacementLink, verify_placement_chain
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    MembershipDocument,
    PeerContractError,
    body_digest,
    verify_membership,
)
from base.cluster.authority.peer_contract.wire import decode_membership_document
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .config import NodeConfig

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ConfiguredPlacement:
    agent: UUID
    chain: Sequence[PlacementLink]
    local: bool
    activate: bool = False
    initial_session_id: str | None = None


@dataclass(frozen=True, slots=True)
class ProvisionedNode:
    trust: ClusterTrust
    local_agents: frozenset[UUID]


def provision(writes: OwnerLocalWrites, config: NodeConfig) -> ProvisionedNode:
    documents = tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    placements = [
        _ConfiguredPlacement(
            entry.agent,
            entry.chain(),
            local=True,
            activate=entry.activate,
            initial_session_id=entry.initial_session_id,
        )
        for entry in config.agents
    ]
    placements.extend(
        _ConfiguredPlacement(entry.agent, entry.chain(), local=False) for entry in config.routes
    )
    for placement in placements:
        head = placement.chain[-1]
        if head.agent != placement.agent or (head.owner_node == config.node) != placement.local:
            raise PeerContractError("placement head does not match its configured agent and role")

    trust = _install_membership(writes, documents)
    active: set[UUID] = set()
    for placement in placements:
        directory = writes.node.agent_state_dir / str(placement.agent)
        if directory.resolve() != directory:
            raise ValueError("agent directory must belong to the locked daemon home")
        directory.mkdir(mode=0o700, exist_ok=True)
        if not placement.activate:
            writes.observe(placement.agent, placement.chain)
        elif _open_local_placement(writes, trust, placement):
            active.add(placement.agent)
    return ProvisionedNode(trust, frozenset(active))


def _open_local_placement(
    writes: OwnerLocalWrites, trust: ClusterTrust, placement: _ConfiguredPlacement
) -> bool:
    head = placement.chain[-1]
    current = _stored_authority(writes, placement.agent)
    if current is not None:
        offered = verify_placement_chain(trust, held=current.placement, chain=placement.chain)
        if offered.generation < current.placement.generation:
            return False
        if current.status is AuthorityStatus.FROZEN and offered == current.placement:
            return False
    if placement.initial_session_id is not None:
        _log.error(
            "Agent %s stays inactive because its initial session is unverified", placement.agent
        )
        return False
    if head.generation == 0:
        writes.activate(placement.agent, placement.chain)
        return True
    if current is None or not current.writable or current.placement.generation != head.generation:
        raise PeerContractError("a noninitial placement must be activated by the transfer protocol")
    return True


def _stored_authority(writes: OwnerLocalWrites, agent: UUID) -> AuthorityState | None:
    node = writes.node
    database = node.agent_state_dir / str(agent) / "agent.db"
    if database.resolve() != database:
        raise ValueError("agent database must belong to the locked daemon home")
    if not database.is_file():
        return None
    authority = AgentAuthorityStore(node.membership.cluster_id, agent, node.local_node)
    with node.commit_gate, read_transaction(database, timeout_s=node.timeout_s) as connection:
        table = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_authority'"
        )
        return None if table.fetchone() is None else authority.read(connection)


def verify_configured_membership(
    log: MembershipLog, documents: Sequence[MembershipDocument]
) -> ClusterTrust:
    offered: ClusterTrust | None = None
    for version, document in enumerate(documents, start=1):
        if document.version != version:
            raise PeerContractError("configured membership must be ordered from its signed genesis")
        offered = verify_membership(
            cluster_id=log.cluster_id,
            operator_key=log.operator_key,
            document=document,
            held=offered.revision if offered is not None else None,
            verify=verify_ed25519,
        )
        if version == 1 and offered.revision.digest != log.genesis_digest:
            raise PeerContractError("configured membership genesis differs from the pinned digest")
    if offered is None:
        raise PeerContractError("configured membership is empty")
    return offered


def require_membership_prefix(
    held: ClusterTrust | None, documents: Sequence[MembershipDocument]
) -> int:
    if held is None:
        return 0
    version = held.revision.version
    if (
        version > len(documents)
        or body_digest(documents[version - 1].signing_bytes()) != held.revision.digest
    ):
        raise PeerContractError("configured membership does not extend the committed head")
    return version


def _install_membership(
    writes: OwnerLocalWrites, documents: Sequence[MembershipDocument]
) -> ClusterTrust:
    node = writes.node
    log = node.membership
    offered = verify_configured_membership(log, documents)
    with (
        node.commit_gate,
        write_transaction(
            node.node_database, darwin=node.darwin, timeout_s=node.timeout_s
        ) as connection,
    ):
        log.create_schema(connection)
        version = require_membership_prefix(log.read(connection), documents)
        for document in documents[version:]:
            log.append(connection, document)
    _ = offered.require_active(node.local_node)
    return offered
