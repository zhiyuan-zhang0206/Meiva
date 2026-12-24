import logging
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.db.sqlite.schema import discard_uninstalled
from base.host.atomic_io import fsync_parent
from base.lm.harness.session.failure import HarnessStillRunningError
from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .config import AgentConfig, NodeConfig, reject_protected_state, require_external_directory
from .history.resume import ResumeEvidenceError, verify_startup_session
from .registry.host_registry import HostRegistry

_log = logging.getLogger(__name__)
# A stopped or hung harness takes about five seconds to end, all of it waiting. Stopped one after the
# other, a few of them would hold back every Agent of the Host.
_STOPS_AT_ONCE = 16


@dataclass(frozen=True, slots=True)
class ProvisionedHost:
    local_agents: frozenset[UUID]
    bridge_agents: frozenset[UUID] = frozenset()
    cloud_agents: frozenset[UUID] = frozenset()


def provision(
    writes: HostLocalWrites,
    config: NodeConfig,
    registry: HostRegistry,
    *,
    home: Path,
    user_home: Path,
    prepare_agent: Callable[[AgentConfig], None] | None = None,
    resume: Callable[[AgentConfig], AgentConfig] = lambda entry: entry,
    switched: frozenset[UUID] = frozenset(),
) -> ProvisionedHost:
    """Get the Agents of the registry ready to run. `resume` gives an entry on the harness its next
    session opens on."""
    active: set[UUID] = set()
    agents = tuple(map(resume, registry.agents.values()))
    for entry in _free_agents(writes, agents):
        other_workspaces = tuple(
            other.workspace
            for other in agents
            if other.agent != entry.agent and other.runner is not Runner.CLOUD
        )
        if _open_local_placement(
            writes,
            entry,
            config,
            registry,
            home=home,
            user_home=user_home,
            other_workspaces=other_workspaces,
            prepare_agent=prepare_agent,
            switched=entry.agent in switched,
        ):
            active.add(entry.agent)
    run_by = {
        runner: frozenset(
            entry.agent for entry in agents if entry.agent in active and entry.runner is runner
        )
        for runner in Runner
    }
    return ProvisionedHost(
        frozenset(active),
        run_by[Runner.BRIDGE],
        run_by[Runner.CLOUD],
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


def ensure_existing_agent_dbs(writes: HostLocalWrites, agents: Iterable[UUID]) -> None:
    """Run declared AGENT_DB migrations on each registered Agent's agent.db before reads.

    One that a killed Host never finished holds nothing and is deleted, so that everything after
    this sees either no database or a complete one."""
    for agent in agents:
        _ensure_existing_agent_db_path(writes, _agent_db_path(writes, agent))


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
    config: NodeConfig,
    registry: HostRegistry,
    *,
    home: Path,
    user_home: Path,
    other_workspaces: tuple[Path, ...],
    prepare_agent: Callable[[AgentConfig], None] | None,
    switched: bool,
) -> bool:
    """Whether the Agent starts."""
    with _agent_snapshot(writes, entry.agent) as conn:
        already_active = conn is not None
        if entry.runner is Runner.HOST:
            try:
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
                return False
    if entry.runner is Runner.BRIDGE:
        try:
            verified = ensure_bridge_workspace(
                entry.workspace,
                home=home,
                other_workspaces=other_workspaces,
            )
            if verified != entry.workspace:
                registry.set_workspace(entry.agent, verified)
        except (OSError, RuntimeError, SQLiteError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its Bridge workspace could not open: %s",
                entry.agent,
                exc,
            )
            return False
    elif entry.runner is Runner.HOST and prepare_agent is not None:
        try:
            prepare_agent(entry)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.error(
                "Agent %s stays inactive because its provider could not start: %s", entry.agent, exc
            )
            return False
    if not already_active:
        writes.activate(entry.agent)
    return True


def _free_agents(
    writes: HostLocalWrites, agents: tuple[AgentConfig, ...]
) -> tuple[AgentConfig, ...]:
    """The Agents to activate, once no harness process of an earlier Host works for them."""
    for entry in agents:
        _ = ensure_placement_directory(writes, entry.agent)
        if entry.activate:
            _ensure_existing_agent_db_path(writes, _agent_db_path(writes, entry.agent))
    wanted = tuple(entry for entry in agents if entry.activate)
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
