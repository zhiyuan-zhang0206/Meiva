import logging
from collections.abc import Callable, Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from base.db.sqlite.schema import discard_uninstalled
from base.host.atomic_io import fsync_parent
from base.lm.harness.session.failure import HarnessStillRunningError
from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    bridge_home,
    record_free_home,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .config import AgentConfig, HostConfig, reject_protected_state, require_external_directory
from .history.resume import ResumeEvidenceError, verify_startup_session

_log = logging.getLogger(__name__)
# A stopped or hung harness takes about five seconds to end, all of it waiting. Stopped one after the
# other, a few of them would hold back every Agent of the Host.
_STOPS_AT_ONCE = 16


@dataclass(frozen=True, slots=True)
class ProvisionedHost:
    local_agents: frozenset[UUID]
    attached_agents: frozenset[UUID] = frozenset()
    record_free_agents: frozenset[UUID] = frozenset()
    workspaces: Mapping[UUID, Path] = field(default_factory=dict[UUID, Path])


def provision(
    writes: HostLocalWrites,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    prepare_agent: Callable[[AgentConfig], None] | None = None,
    switched: frozenset[UUID] = frozenset(),
) -> ProvisionedHost:
    for route in config.routes:
        if route.host_node == config.node:
            raise PeerContractError("a route must name another node")
    active: set[UUID] = set()
    attached: set[UUID] = set()
    record_free: set[UUID] = set()
    workspaces: dict[UUID, Path] = {}
    for entry in _free_agents(writes, config):
        other_workspaces = tuple(
            other.workspace
            for other in config.agents
            if other.agent != entry.agent and not other.record_free
        )
        placed = _open_local_placement(
            writes,
            entry,
            config,
            home=home,
            user_home=user_home,
            other_workspaces=other_workspaces,
            prepare_agent=prepare_agent,
            switched=entry.agent in switched,
        )
        if placed is None:
            continue
        ownership, workspace = placed
        active.add(entry.agent)
        if ownership == "attached":
            attached.add(entry.agent)
        if ownership == "record_free":
            record_free.add(entry.agent)
        if workspace is not None:
            workspaces[entry.agent] = workspace
    return ProvisionedHost(
        frozenset(active),
        frozenset(attached),
        frozenset(record_free),
        MappingProxyType(workspaces),
    )


def ensure_bridge_workspace(
    workspace: Path,
    *,
    home: Path,
    other_workspaces: Iterable[Path] = (),
) -> Path:
    if not workspace.is_absolute():
        raise ValueError(f"an existing absolute directory is required: {workspace}")
    if workspace.is_symlink():
        raise ValueError("Bridge Agent workspace must not be a symlink")
    if workspace.exists() and not workspace.is_dir():
        raise ValueError(f"Bridge Agent workspace is not a directory: {workspace}")
    resolved_home = home.resolve()
    candidate = workspace.resolve()
    reject_protected_state(candidate, home=resolved_home)
    _reject_overlapping_workspace(candidate, other_workspaces)
    created = not workspace.exists()
    if created:
        workspace.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        workspace.mkdir(mode=0o700, exist_ok=True)
    verified = require_external_directory(workspace, home=resolved_home)
    _reject_overlapping_workspace(verified, other_workspaces)
    if created:
        verified.chmod(0o700)
        fsync_parent(verified)
    return verified


def _reject_overlapping_workspace(candidate: Path, other_workspaces: Iterable[Path]) -> None:
    for other in other_workspaces:
        resolved_other = other.resolve()
        if candidate.is_relative_to(resolved_other) or resolved_other.is_relative_to(candidate):
            raise ValueError("Bridge Agent workspace overlaps another Agent workspace")


def ensure_placement_directory(writes: HostLocalWrites, agent: UUID) -> Path:
    directory = writes.node.agent_state_dir / str(agent)
    if directory.resolve() != directory:
        raise ValueError("agent directory must belong to the locked daemon home")
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def ensure_existing_agent_dbs(writes: HostLocalWrites) -> None:
    """Run declared AGENT_DB migrations on every existing local agent.db before reads.

    One that a killed Host never finished holds nothing and is deleted, so that everything after
    this sees either no database or a complete one."""
    state_dir = writes.node.agent_state_dir
    if not state_dir.is_dir():
        return
    for entry in sorted(state_dir.iterdir()):
        if not entry.is_dir():
            continue
        _ensure_existing_agent_db_path(writes, entry / "agent.db")


def _agent_db_path(writes: HostLocalWrites, agent: UUID) -> Path:
    return writes.node.agent_state_dir / str(agent) / "agent.db"


def _ensure_existing_agent_db_path(writes: HostLocalWrites, database: Path) -> None:
    node = writes.node
    with node.commit_gate:
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        if discard_uninstalled(database, timeout_s=node.timeout_s):
            _log.warning(
                "The database of Agent %s was never finished; it is created again",
                database.parent.name,
            )
        if not database.is_file():
            return
        _ = AGENT_DB.migrate_existing(database, darwin=node.darwin, timeout_s=node.timeout_s)


def _open_local_placement(
    writes: HostLocalWrites,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    other_workspaces: tuple[Path, ...],
    prepare_agent: Callable[[AgentConfig], None] | None,
    switched: bool,
) -> tuple[Literal["managed", "attached", "record_free"], Path | None] | None:
    ownership: Literal["attached", "record_free"] | None = None
    with _agent_snapshot(writes, entry.agent) as conn:
        already_active = conn is not None
        try:
            ownership = _selected_client(conn, entry)
            if ownership is None:
                verify_startup_session(
                    conn,
                    entry,
                    config,
                    home=home,
                    user_home=user_home,
                    switched=switched,
                )
        except ResumeEvidenceError as exc:
            _log.error(
                "Agent %s stays inactive because its runtime resume was refused: %s",
                entry.agent,
                exc,
            )
            return None
    if ownership == "record_free":
        return "record_free", None
    if ownership == "attached":
        try:
            workspace = ensure_bridge_workspace(
                entry.workspace,
                home=home,
                other_workspaces=other_workspaces,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its Bridge workspace could not open: %s",
                entry.agent,
                exc,
            )
            return None
        return "attached", workspace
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
    return "managed", None


def _free_agents(writes: HostLocalWrites, config: HostConfig) -> tuple[AgentConfig, ...]:
    """The Agents to activate, once no harness process of an earlier Host works for them."""
    for entry in config.agents:
        if entry.host_node != config.node:
            raise PeerContractError("a configured agent must be hosted on this node")
        _ = ensure_placement_directory(writes, entry.agent)
        if entry.activate:
            _ensure_existing_agent_db_path(writes, _agent_db_path(writes, entry.agent))
    wanted = tuple(entry for entry in config.agents if entry.activate)
    refused = stop_old_harnesses(
        [entry.agent for entry in wanted], lambda agent: _reap_harness_process(writes, agent)
    )
    return tuple(entry for entry in wanted if entry.agent not in refused)


def stop_old_harnesses(agents: Iterable[UUID], stop: Callable[[UUID], None]) -> frozenset[UUID]:
    """Stop the recorded harness process of each Agent, all at once. Returns the Agents that must
    stay inactive because theirs could not be read or stopped."""

    def refused(agent: UUID) -> bool:
        try:
            stop(agent)
        except HarnessStillRunningError as exc:
            # Opening the session tries again, and says on the timeline why it cannot.
            _log.error("Agent %s: %s", agent, exc)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its harness process could not be reaped: %s",
                agent,
                exc,
            )
            return True
        return False

    with ThreadPoolExecutor(max_workers=_STOPS_AT_ONCE) as pool:
        results = {agent: pool.submit(refused, agent) for agent in agents}
        return frozenset(agent for agent, result in results.items() if result.result())


def _reap_harness_process(writes: HostLocalWrites, agent: UUID) -> None:
    with _agent_snapshot(writes, agent) as conn:
        if conn is None:
            return
        process = read_harness_process(conn)
    if process is not None:
        HarnessProcessRecord(writes).reap(agent)


def _selected_client(
    conn: Connection | None,
    entry: AgentConfig,
) -> Literal["attached", "record_free"] | None:
    if entry.record_free:
        if conn is None or not record_free_home(conn):
            raise ResumeEvidenceError("The record-free client requires a staged ordinary home")
        return "record_free"
    if conn is not None and record_free_home(conn):
        raise ResumeEvidenceError("The record-free home requires a record-free Agent")
    if conn is not None and bridge_home(conn):
        return "attached"
    return None


@contextmanager
def _agent_snapshot(writes: HostLocalWrites, agent: UUID) -> Generator[Connection | None]:
    node = writes.node
    database = _agent_db_path(writes, agent)
    if database.resolve() != database:
        raise ValueError("agent database must belong to the locked daemon home")
    if not database.is_file():
        yield None
        return
    with node.commit_gate, AGENT_DB.read(database, timeout_s=node.timeout_s) as connection:
        yield connection
