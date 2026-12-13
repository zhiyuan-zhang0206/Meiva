import logging
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAgentAliases,
    verify_legacy_aliases,
)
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

from .config import AgentConfig, LegacyAliasConfig, NodeConfig
from .resume import ResumeEvidenceError, verify_initial_session

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ConfiguredPlacement:
    agent: UUID
    chain: Sequence[PlacementLink]
    local: bool
    activate: bool = False


@dataclass(frozen=True, slots=True)
class ProvisionedNode:
    trust: ClusterTrust
    local_agents: frozenset[UUID]
    initial_sessions: Mapping[UUID, str]
    aliases: LegacyAgentAliases | None = None


def provision(
    writes: OwnerLocalWrites, config: NodeConfig, *, home: Path, euid: int | None = None
) -> ProvisionedNode:
    documents = tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    placements = [
        _ConfiguredPlacement(entry.agent, entry.chain(), local=True, activate=entry.activate)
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
    aliases = _install_legacy_aliases(writes, trust, config.legacy_aliases)
    active: set[UUID] = set()
    sessions: dict[UUID, str] = {}
    entries = {entry.agent: entry for entry in config.agents}
    for placement in placements:
        directory = writes.node.agent_state_dir / str(placement.agent)
        if directory.resolve() != directory:
            raise ValueError("agent directory must belong to the locked daemon home")
        directory.mkdir(mode=0o700, exist_ok=True)
        if not placement.activate:
            writes.observe(placement.agent, placement.chain)
            continue
        admitted, initial_session = _open_local_placement(
            writes, trust, placement, entries[placement.agent], config, home=home, euid=euid
        )
        if admitted:
            active.add(placement.agent)
            if initial_session is not None:
                sessions[placement.agent] = initial_session
    return ProvisionedNode(trust, frozenset(active), sessions, aliases)


def _install_legacy_aliases(
    writes: OwnerLocalWrites, trust: ClusterTrust, config: LegacyAliasConfig | None
) -> LegacyAgentAliases | None:
    aliases = (
        None
        if config is None
        else verify_legacy_aliases(
            trust, *config.document.evidence(), expected_cut=config.source_sha256
        )
    )
    node = writes.node
    with (
        node.commit_gate,
        write_transaction(
            node.node_database, darwin=node.darwin, timeout_s=node.timeout_s
        ) as connection,
    ):
        if aliases is None:
            table = connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'legacy_agent_alias_head'"
            )
            if table.fetchone() is not None:
                raise PeerContractError("configured legacy Agent alias cut is missing")
            return None
        _ = connection.execute(
            "CREATE TABLE IF NOT EXISTS legacy_agent_alias_head ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL) STRICT"
        )
        _ = connection.execute(
            "INSERT INTO legacy_agent_alias_head (singleton, digest) VALUES (1, ?) "
            "ON CONFLICT (singleton) DO NOTHING",
            (aliases.digest,),
        )
        if connection.execute(
            "SELECT digest FROM legacy_agent_alias_head WHERE singleton = 1"
        ).fetchone() != (aliases.digest,):
            raise PeerContractError("configured legacy Agent aliases differ from the committed cut")
    return aliases


def _open_local_placement(
    writes: OwnerLocalWrites,
    trust: ClusterTrust,
    placement: _ConfiguredPlacement,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    euid: int | None,
) -> tuple[bool, str | None]:
    with _agent_snapshot(writes, placement.agent) as conn:
        current = _stored_authority(writes, placement.agent, conn)
        if not _allows_start(trust, placement, current):
            return False, None
        try:
            session = verify_initial_session(
                conn,
                entry,
                config,
                home=home,
                agent_directory=writes.node.agent_state_dir / str(placement.agent),
                euid=euid,
            )
        except ResumeEvidenceError as exc:
            _log.error(
                "Agent %s stays inactive because its runtime resume was refused: %s",
                entry.agent,
                exc,
            )
            return False, None
        native_import = entry.native is not None and entry.migration_receipt_sha256 is not None
        if (native_import or session is not None) and (
            current is None or current.placement.generation < 0
        ):
            _log.error("Agent %s cannot resume an import without committed placement", entry.agent)
            return False, None
    if placement.chain[-1].generation == 0:
        writes.activate(placement.agent, placement.chain)
    return True, session


def _allows_start(
    trust: ClusterTrust, placement: _ConfiguredPlacement, current: AuthorityState | None
) -> bool:
    head = placement.chain[-1]
    if current is not None:
        offered = verify_placement_chain(trust, held=current.placement, chain=placement.chain)
        if offered.generation < current.placement.generation:
            return False
        if current.status is AuthorityStatus.FROZEN and offered == current.placement:
            return False
    if head.generation != 0 and (
        current is None or not current.writable or current.placement.generation != head.generation
    ):
        raise PeerContractError("a noninitial placement must be activated by the transfer protocol")
    return True


@contextmanager
def _agent_snapshot(writes: OwnerLocalWrites, agent: UUID) -> Generator[Connection | None]:
    node = writes.node
    database = node.agent_state_dir / str(agent) / "agent.db"
    if database.resolve() != database:
        raise ValueError("agent database must belong to the locked daemon home")
    if not database.is_file():
        yield None
        return
    with node.commit_gate, read_transaction(database, timeout_s=node.timeout_s) as connection:
        yield connection


def _stored_authority(
    writes: OwnerLocalWrites, agent: UUID, conn: Connection | None
) -> AuthorityState | None:
    if conn is None:
        return None
    node = writes.node
    authority = AgentAuthorityStore(node.membership.cluster_id, agent, node.local_node)
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_authority'"
    )
    return None if table.fetchone() is None else authority.read(conn)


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
