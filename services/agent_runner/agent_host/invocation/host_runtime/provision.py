import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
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
from base.db.sqlite.write import read_transaction, write_transaction
from base.paths import memory_dir
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    read_client_binding,
    record_free_home,
)

from .config import AgentConfig, LegacyAliasConfig, NodeConfig
from .history.resume import ResumeEvidenceError, verify_startup_session

_log = logging.getLogger(__name__)

# Schema objects a previous activate/observe created; a missing one forces the write path.
_OBSERVED_TABLES = ("host_authority", "placement_link")
_ACTIVE_TABLES = (
    *_OBSERVED_TABLES,
    "host_inbox",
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
class ProvisionedHost:
    trust: ClusterTrust
    local_agents: frozenset[UUID]
    aliases: LegacyAgentAliases | None = None
    attached_agents: frozenset[UUID] = frozenset()
    record_free_agents: frozenset[UUID] = frozenset()


def provision(
    writes: HostLocalWrites,
    config: NodeConfig,
    *,
    home: Path,
    user_home: Path,
    euid: int | None = None,
    prepare_agent: Callable[[AgentConfig], None] | None = None,
) -> ProvisionedHost:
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
    attached: set[UUID] = set()
    record_free: set[UUID] = set()
    entries = {entry.agent: entry for entry in config.agents}
    for placement in placements:
        _ = ensure_placement_directory(writes, placement.agent)
        if not placement.activate:
            _observe_if_changed(writes, trust, placement)
            continue
        ownership = _open_local_placement(
            writes,
            trust,
            placement,
            entries[placement.agent],
            config,
            aliases=aliases,
            home=home,
            user_home=user_home,
            euid=euid,
            prepare_agent=prepare_agent,
        )
        if ownership is not None:
            active.add(placement.agent)
        if ownership == "attached":
            attached.add(placement.agent)
        if ownership == "record_free":
            record_free.add(placement.agent)
    return ProvisionedHost(
        trust, frozenset(active), aliases, frozenset(attached), frozenset(record_free)
    )


def ensure_placement_directory(writes: HostLocalWrites, agent: UUID) -> Path:
    directory = writes.node.agent_state_dir / str(agent)
    if directory.resolve() != directory:
        raise ValueError("agent directory must belong to the locked daemon home")
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def _has_tables(conn: Connection, *names: str) -> bool:
    return all(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
        for name in names
    )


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
    prepare_agent: Callable[[AgentConfig], None] | None,
) -> Literal["managed", "attached", "record_free"] | None:
    with _agent_snapshot(writes, placement.agent) as conn:
        current = _stored_authority(writes, placement.agent, conn)
        if not _allows_start(trust, placement, current):
            return None
        already_active = (
            conn is not None
            and _has_tables(conn, *_ACTIVE_TABLES)
            and _is_current(trust, placement, current, active=True)
        )
        try:
            _verify_local_alias(entry, placement.chain[0], aliases)
            if ownership := _selected_client(conn, entry, already_active=already_active):
                return ownership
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
            return None
        native_import = entry.native is not None and entry.migration_receipt_sha256 is not None
        if native_import and (current is None or not current.placement.digests):
            _log.error("Agent %s cannot resume an import without committed placement", entry.agent)
            return None
    if prepare_agent is not None:
        try:
            prepare_agent(entry)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its provider could not start: %s", entry.agent, exc
            )
            return None
    if placement.chain[-1].generation == 0 and not already_active:
        writes.activate(placement.agent, placement.chain)
    return "managed"


def _selected_client(
    conn: Connection | None,
    entry: AgentConfig,
    *,
    already_active: bool,
) -> Literal["attached", "record_free"] | None:
    if entry.record_free:
        if conn is None or not already_active or not record_free_home(conn):
            raise ResumeEvidenceError("The record-free client requires a staged ordinary home")
        return "record_free"
    if conn is not None and (read_client_binding(conn) is not None or record_free_home(conn)):
        if entry.harness is not Harness.ANTIGRAVITY or not already_active or record_free_home(conn):
            raise ResumeEvidenceError("Attached session requires an active Antigravity home")
        return "attached"
    return None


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
        offered = verify_placement_chain(trust, held=current.placement, chain=placement.chain)
        if len(offered.digests) < len(current.placement.digests):
            return False
        if current.status is AuthorityStatus.FROZEN and offered == current.placement:
            return False
    if head.generation != 0 and (
        current is None
        or not current.writable
        or len(current.placement.digests) != head.generation + 1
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
    with node.commit_gate, read_transaction(database, timeout_s=node.timeout_s) as connection:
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
    return memory_dir(home=home, fallback_home=user_home / ".meiva")
