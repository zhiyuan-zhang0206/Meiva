import logging
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.runtime_events.host_provider_writer import provider_writer_pending
from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAgentAliases,
    verify_legacy_aliases,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    MembershipDocument,
    PeerContractError,
    body_digest,
    verify_membership,
)
from base.cluster.authority.peer_contract.wire import decode_membership_document
from base.daemon.schedules.host_definition import read_host_schedules
from base.db.sqlite.agent_migration import (
    agent_db_needs_host_migration,
    ensure_agent_db_migrated,
    migrate_agent_db,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.paths import memory_dir
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

from .config import AgentConfig, LegacyAliasConfig, NodeConfig
from .history import read_verified_directory_facts
from .history.resume import ResumeEvidenceError, verify_startup_session

_log = logging.getLogger(__name__)

# Schema objects a previous activate/observe created; a missing one forces the write path.
_OBSERVED_TABLES = ("host_authority", "placement_link")
_ACTIVE_TABLES = (
    *_OBSERVED_TABLES,
    "host_inbox",
    "schedule_occurrences",
    "agent_publications",
    "publication_read_state",
)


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
    aliases: LegacyAgentAliases | None = None


def provision(
    writes: HostLocalWrites,
    config: NodeConfig,
    *,
    home: Path,
    user_home: Path,
    euid: int | None = None,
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
        if head.agent != placement.agent or (head.host_node == config.node) != placement.local:
            raise PeerContractError("placement head does not match its configured agent and role")

    trust = _install_membership(writes, documents)
    aliases = _install_legacy_aliases(writes, trust, config.legacy_aliases)
    active: set[UUID] = set()
    entries = {entry.agent: entry for entry in config.agents}
    for placement in placements:
        directory = ensure_placement_directory(writes, placement.agent)
        entry = entries.get(placement.agent)
        if entry is not None and entry.directory_only:
            _seal_directory_only(
                writes, trust, entry, aliases=aliases, directory=directory, euid=euid
            )
            continue
        if not placement.activate:
            _observe_if_changed(writes, trust, placement)
            continue
        blocked = entries[placement.agent].unavailable_policy()
        if blocked is not None:
            _log.warning("Agent %s stays inactive: %s", placement.agent, blocked)
            _observe_if_changed(writes, trust, placement)
            continue
        if _open_local_placement(
            writes,
            trust,
            placement,
            entries[placement.agent],
            config,
            aliases=aliases,
            home=home,
            user_home=user_home,
            euid=euid,
        ):
            active.add(placement.agent)
    return ProvisionedNode(trust, frozenset(active), aliases)


def ensure_placement_directory(writes: HostLocalWrites, agent: UUID) -> Path:
    directory = writes.node.agent_state_dir / str(agent)
    if directory.resolve() != directory:
        raise ValueError("agent directory must belong to the locked daemon home")
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def _seal_directory_only(
    writes: HostLocalWrites,
    trust: ClusterTrust,
    entry: AgentConfig,
    *,
    aliases: LegacyAgentAliases | None,
    directory: Path,
    euid: int | None,
) -> None:
    database = directory / "agent.db"
    if database.resolve() != database or not database.is_file():
        raise PeerContractError("directory-only Agent lacks its staged authority database")
    alias = None if aliases is None else aliases.by_agent.get(entry.agent)
    receipt, source = entry.migration_receipt_sha256, entry.directory_source_sha256
    if alias is None or receipt is None or source is None or euid is None:
        raise PeerContractError("directory-only Agent requires verified alias, receipt, and source")
    node = writes.node
    authority = AgentAuthorityStore(trust.cluster_id, entry.agent, node.local_node)
    with node.commit_gate:
        with read_transaction(database, timeout_s=node.timeout_s) as snapshot:
            if _already_sealed(snapshot, authority, entry, directory, alias, receipt, source, euid):
                return
        _seal_in_write_transaction(
            writes, trust, entry, authority, directory, database, alias, receipt, source, euid
        )


def _already_sealed(
    conn: Connection,
    authority: AgentAuthorityStore,
    entry: AgentConfig,
    directory: Path,
    alias: int,
    receipt: str,
    source: str,
    euid: int,
) -> bool:
    """Read-only proof that a previous boot already sealed this directory-only Agent."""
    if agent_db_needs_host_migration(conn):
        return False
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_authority'"
    )
    if table.fetchone() is None:
        return False
    try:
        current, chain = authority.read_placement_evidence(conn)
        if (
            current.status is not AuthorityStatus.DIRECTORY_ONLY
            or not chain
            or current.placement.host_node != authority.local_node
            or tuple(entry.chain()) != chain
        ):
            return False
        _ = read_verified_directory_facts(
            conn,
            directory,
            entry.agent,
            chain,
            receipt,
            source,
            alias=alias,
            euid=euid,
            directory_only=True,
        )
    except PeerContractError:
        return False
    return not _pending_directory_work(conn)


def _seal_in_write_transaction(
    writes: HostLocalWrites,
    trust: ClusterTrust,
    entry: AgentConfig,
    authority: AgentAuthorityStore,
    directory: Path,
    database: Path,
    alias: int,
    receipt: str,
    source: str,
    euid: int,
) -> None:
    node = writes.node
    with write_transaction(database, darwin=node.darwin, timeout_s=node.timeout_s) as conn:
        _ = migrate_agent_db(conn)
        current, chain = authority.read_placement_evidence(conn)
        if (
            not chain
            or current.placement.host_node != node.local_node
            or tuple(entry.chain()) != chain
        ):
            raise PeerContractError("directory-only Agent placement differs from staged custody")
        _ = read_verified_directory_facts(
            conn,
            directory,
            entry.agent,
            chain,
            receipt,
            source,
            alias=alias,
            euid=euid,
            directory_only=True,
        )
        if _pending_directory_work(conn):
            raise PeerContractError("directory-only Agent has unresolved executable work")
        authority.seal_directory_only(conn, trust=trust)


def _has_tables(conn: Connection, *names: str) -> bool:
    return all(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
        for name in names
    )


def _pending_directory_work(conn: Connection) -> bool:
    checks = (
        ("host_inbox", "SELECT 1 FROM host_inbox LIMIT 1"),
        (
            "host_turns",
            "SELECT 1 FROM host_turns WHERE status IN ('running', 'reconciliation_required') LIMIT 1",
        ),
        (
            "agent_message_outbox",
            "SELECT 1 FROM agent_message_outbox WHERE inbox_id IS NULL LIMIT 1",
        ),
        (
            "schedule_occurrences",
            "SELECT 1 FROM schedule_occurrences WHERE state <> 'completed' LIMIT 1",
        ),
    )
    if provider_writer_pending(conn) or any(row.enabled for row in read_host_schedules(conn)):
        return True
    for table, statement in checks:
        schema = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)
        )
        if schema.fetchone() is not None and conn.execute(statement).fetchone() is not None:
            return True
    return False


def _install_legacy_aliases(
    writes: HostLocalWrites, trust: ClusterTrust, config: LegacyAliasConfig | None
) -> LegacyAgentAliases | None:
    aliases = (
        None
        if config is None
        else verify_legacy_aliases(
            trust, *config.document.evidence(), expected_cut=config.source_sha256
        )
    )
    node = writes.node
    if aliases is not None and node.node_database.is_file():
        with (
            node.commit_gate,
            read_transaction(node.node_database, timeout_s=node.timeout_s) as probe,
        ):
            if _has_tables(probe, "legacy_agent_alias_head") and probe.execute(
                "SELECT digest FROM legacy_agent_alias_head WHERE singleton = 1"
            ).fetchone() == (aliases.digest,):
                return aliases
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
    writes: HostLocalWrites,
    trust: ClusterTrust,
    placement: _ConfiguredPlacement,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    aliases: LegacyAgentAliases | None,
    home: Path,
    user_home: Path,
    euid: int | None,
) -> bool:
    with _agent_snapshot(writes, placement.agent) as conn:
        current = _stored_authority(writes, placement.agent, conn)
        if not _allows_start(trust, placement, current):
            return False
        already_active = (
            conn is not None
            and _has_tables(conn, *_ACTIVE_TABLES)
            and _is_current(trust, placement, current, active=True)
        )
        try:
            _verify_local_alias(entry, placement.chain[0], aliases)
            verify_startup_session(
                conn,
                entry,
                config,
                home=home,
                user_home=user_home,
                agent_directory=writes.node.agent_state_dir / str(placement.agent),
                euid=euid,
            )
        except ResumeEvidenceError as exc:
            _log.error(
                "Agent %s stays inactive because its runtime resume was refused: %s",
                entry.agent,
                exc,
            )
            return False
        native_import = entry.native is not None and entry.migration_receipt_sha256 is not None
        if native_import and (current is None or current.placement.generation < 0):
            _log.error("Agent %s cannot resume an import without committed placement", entry.agent)
            return False
    if placement.chain[-1].generation == 0 and not already_active:
        writes.activate(placement.agent, placement.chain)
    return True


def _is_current(
    trust: ClusterTrust,
    placement: _ConfiguredPlacement,
    current: AuthorityState | None,
    *,
    active: bool,
) -> bool:
    """Whether the stored authority already equals the configured placement.

    Read-only: a mismatch or an invalid chain returns False so the write path decides and raises.
    """
    if current is None:
        return False
    try:
        offered = verify_placement_chain(trust, held=current.placement, chain=placement.chain)
    except PeerContractError:
        return False
    if offered != current.placement:
        return False
    return current.status is AuthorityStatus.ACTIVE if active else True


def _observe_if_changed(
    writes: HostLocalWrites, trust: ClusterTrust, placement: _ConfiguredPlacement
) -> None:
    with _agent_snapshot(writes, placement.agent) as conn:
        current = _stored_authority(writes, placement.agent, conn)
        if (
            conn is not None
            and _has_tables(conn, *_OBSERVED_TABLES)
            and _is_current(trust, placement, current, active=False)
        ):
            return
    writes.observe(placement.agent, placement.chain)


def _verify_local_alias(
    entry: AgentConfig, origin: PlacementLink, aliases: LegacyAgentAliases | None
) -> None:
    handoff = entry.external_handoff
    alias = None if aliases is None else aliases.by_agent.get(entry.agent)
    if handoff is not None and handoff.alias is not None and alias != handoff.alias:
        raise ResumeEvidenceError("External handoff lacks its verified original alias")
    if entry.native is None or entry.migration_receipt_sha256 is not None:
        return
    if origin.kind is LinkKind.ORIGIN and alias != entry.native.thread_id:
        raise ResumeEvidenceError("Native Agent lacks its verified original alias")


def _allows_start(
    trust: ClusterTrust, placement: _ConfiguredPlacement, current: AuthorityState | None
) -> bool:
    head = placement.chain[-1]
    if current is not None:
        if current.status is AuthorityStatus.DIRECTORY_ONLY:
            return False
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
def _agent_snapshot(writes: HostLocalWrites, agent: UUID) -> Generator[Connection | None]:
    node = writes.node
    database = node.agent_state_dir / str(agent) / "agent.db"
    if database.resolve() != database:
        raise ValueError("agent database must belong to the locked daemon home")
    if not database.is_file():
        yield None
        return
    with node.commit_gate:
        _ = ensure_agent_db_migrated(database, darwin=node.darwin, timeout_s=node.timeout_s)
        with read_transaction(database, timeout_s=node.timeout_s) as connection:
            yield connection


def _stored_authority(
    writes: HostLocalWrites, agent: UUID, conn: Connection | None
) -> AuthorityState | None:
    if conn is None:
        return None
    node = writes.node
    authority = AgentAuthorityStore(node.membership.cluster_id, agent, node.local_node)
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_authority'"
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
    writes: HostLocalWrites, documents: Sequence[MembershipDocument]
) -> ClusterTrust:
    node = writes.node
    log = node.membership
    offered = verify_configured_membership(log, documents)
    if node.node_database.is_file():
        with (
            node.commit_gate,
            read_transaction(node.node_database, timeout_s=node.timeout_s) as probe,
        ):
            if _has_tables(probe, "membership_log", "membership_head"):
                held = log.read(probe)
                if held is not None and require_membership_prefix(held, documents) == len(
                    documents
                ):
                    _ = offered.require_active(node.local_node)
                    return offered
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


def vault_memory_root(home: Path, user_home: Path) -> Path:
    local_mem = home / "vault" / "memory"
    if local_mem.is_dir():
        return local_mem
    user_mem = user_home / ".meiva" / "vault" / "memory"
    if user_mem.is_dir():
        return user_mem
    return memory_dir(home=home)
