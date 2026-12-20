import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAgentAliases,
    index_legacy_aliases,
)
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.external.harness_process import (
    HarnessProcessRecord,
)
from services.agent_runner.agent_host.invocation.harness_process_store import read_harness_process
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    read_client_binding,
    record_free_home,
)

from .config import AgentConfig, HostConfig
from .history.resume import ResumeEvidenceError, verify_startup_session

_log = logging.getLogger(__name__)

_ACTIVE_TABLES = (
    "host_authority",
    "host_inbox",
    "agent_publications",
    "publication_read_state",
)


@dataclass(frozen=True, slots=True)
class ProvisionedHost:
    local_agents: frozenset[UUID]
    aliases: LegacyAgentAliases | None = None
    attached_agents: frozenset[UUID] = frozenset()
    record_free_agents: frozenset[UUID] = frozenset()


def provision(
    writes: HostLocalWrites,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    prepare_agent: Callable[[AgentConfig], None] | None = None,
) -> ProvisionedHost:
    for route in config.routes:
        if route.host_node == config.node:
            raise PeerContractError("a route must name another node")
    aliases = None if config.legacy_aliases is None else index_legacy_aliases(config.legacy_aliases)
    active: set[UUID] = set()
    attached: set[UUID] = set()
    record_free: set[UUID] = set()
    for entry in config.agents:
        if entry.host_node != config.node:
            raise PeerContractError("a configured agent must be hosted on this node")
        _ = ensure_placement_directory(writes, entry.agent)
        if not entry.activate:
            continue
        ownership = _open_local_placement(
            writes,
            entry,
            config,
            aliases=aliases,
            home=home,
            user_home=user_home,
            prepare_agent=prepare_agent,
        )
        if ownership is not None:
            active.add(entry.agent)
        if ownership == "attached":
            attached.add(entry.agent)
        if ownership == "record_free":
            record_free.add(entry.agent)
    return ProvisionedHost(frozenset(active), aliases, frozenset(attached), frozenset(record_free))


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


def _open_local_placement(
    writes: HostLocalWrites,
    entry: AgentConfig,
    config: HostConfig,
    *,
    aliases: LegacyAgentAliases | None,
    home: Path,
    user_home: Path,
    prepare_agent: Callable[[AgentConfig], None] | None,
) -> Literal["managed", "attached", "record_free"] | None:
    try:
        _reap_harness_process(writes, entry.agent)
    except (OSError, RuntimeError, ValueError) as exc:
        _log.error(
            "Agent %s stays inactive because its harness process could not be reaped: %s",
            entry.agent,
            exc,
        )
        return None
    with _agent_snapshot(writes, entry.agent) as conn:
        already_active = conn is not None and _has_tables(conn, *_ACTIVE_TABLES)
        try:
            _verify_local_alias(entry, aliases)
            if ownership := _selected_client(conn, entry, already_active=already_active):
                return ownership
            verify_startup_session(
                conn,
                entry,
                config,
                home=home,
                user_home=user_home,
            )
        except ResumeEvidenceError as exc:
            _log.error(
                "Agent %s stays inactive because its runtime resume was refused: %s",
                entry.agent,
                exc,
            )
            return None
    if prepare_agent is not None:
        try:
            prepare_agent(entry)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its provider could not start: %s", entry.agent, exc
            )
            return None
    if not already_active:
        writes.activate(entry.agent)
    return "managed"


def _reap_harness_process(writes: HostLocalWrites, agent: UUID) -> None:
    with _agent_snapshot(writes, agent) as conn:
        if conn is None or not _has_tables(conn, *_ACTIVE_TABLES):
            return
        process = read_harness_process(conn)
    if process is not None:
        HarnessProcessRecord(writes).reap(agent)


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


def _verify_local_alias(entry: AgentConfig, aliases: LegacyAgentAliases | None) -> None:
    handoff = entry.external_handoff
    alias = None if aliases is None else aliases.by_agent.get(entry.agent)
    if handoff is not None and handoff.alias is not None and alias != handoff.alias:
        raise ResumeEvidenceError("External handoff lacks its verified original alias")
    if entry.meiva_harness is None:
        return
    if alias is not None and alias != entry.meiva_harness.thread_id:
        raise ResumeEvidenceError("Meiva Harness agent lacks its verified original alias")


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
