import logging
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.db.sqlite.schema import SchemaVersionError, discard_uninstalled
from base.host.atomic_io import fsync_parent
from base.lm.harness.session.failure import HarnessStillRunningError
from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    NotStarted,
    read_agent_roster_flags,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import RosterFlags, Runner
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


class _RefusedError(RuntimeError):
    """Why this one Agent stays inactive."""


def _leave_out(writes: HostLocalWrites, agent: UUID, why: NotStarted) -> None:
    writes.unstarted[agent] = why
    _log.error("Agent %s stays inactive because %s", agent, why.reason)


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
    """Start each Agent of the registry on its own: whatever is wrong with one leaves that one out,
    with the reason in `writes.unstarted`. `resume` gives an entry on the harness its next session
    opens on."""
    active: set[UUID] = set()
    agents = tuple(map(resume, registry.agents.values()))
    for entry in _free_agents(writes, agents):
        other_workspaces = tuple(
            other.workspace
            for other in agents
            if other.agent != entry.agent and other.runner is not Runner.CLOUD
        )
        try:
            _open_local_placement(
                writes,
                entry,
                config,
                registry,
                home=home,
                user_home=user_home,
                other_workspaces=other_workspaces,
                prepare_agent=prepare_agent,
                switched=entry.agent in switched,
            )
        except _RefusedError as refused:
            _leave_out(writes, entry.agent, NotStarted(str(refused)))
            continue
        except (Exception, SchemaVersionError) as error:
            _leave_out(writes, entry.agent, NotStarted(f"it could not start: {error}"))
            continue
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


def ensure_existing_agent_dbs(writes: HostLocalWrites, agents: Iterable[UUID]) -> bool:
    """Run declared AGENT_DB migrations on each registered Agent's agent.db before reads.

    One that a killed Host never finished holds nothing and is deleted, so that everything after
    this sees either no database or a complete one. An Agent whose database does not open is left
    out alone, and its file is touched no more, however many they are. Also reconciles the sparse
    `host_agent_roster_flags` index in `host.db` from each readable database. Returns whether there
    are such databases and none of them opened: whoever installed this release then takes it back."""
    opened = refused = 0
    observed: dict[UUID, RosterFlags] = {}
    for agent in agents:
        try:
            flags = _ensure_existing_agent_db_path(writes, agent, _agent_db_path(writes, agent))
            if flags is not None:
                opened += 1
                observed[agent] = flags
        except (Exception, SchemaVersionError) as error:
            refused += 1
            why = f"its database did not open: {type(error).__name__}: {error}"
            _leave_out(writes, agent, NotStarted(why, readable=False))
    if observed:
        writes.reconcile_roster_flags(observed)
    return refused > 0 and opened == 0


def _agent_db_path(writes: HostLocalWrites, agent: UUID) -> Path:
    return writes.node.agent_state_dir / str(agent) / "agent.db"


def _ensure_existing_agent_db_path(
    writes: HostLocalWrites, agent: UUID, database: Path
) -> RosterFlags | None:
    """Return the Agent's roster flags if its database exists and matches this release."""
    node = writes.node
    with writes.agent_gate(agent):
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        if discard_uninstalled(database, timeout_s=node.timeout_s):
            _log.warning(
                "The database of Agent %s was never finished; it is created again",
                database.parent.name,
            )
        if not database.is_file():
            return None
        _ = AGENT_DB.migrate_existing(database, darwin=node.darwin, timeout_s=node.timeout_s)
        with AGENT_DB.read(database, timeout_s=node.timeout_s) as conn:
            return read_agent_roster_flags(conn)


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
) -> None:
    """Start one Agent; raises when it cannot start."""
    _ = ensure_placement_directory(writes, entry.agent)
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
                raise _RefusedError(f"its runtime resume was refused: {exc}") from exc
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
            raise _RefusedError(f"its Bridge workspace could not open: {exc}") from exc
    elif entry.runner is Runner.HOST and prepare_agent is not None:
        try:
            prepare_agent(entry)
        except (OSError, RuntimeError, ValueError) as exc:
            raise _RefusedError(f"its provider could not start: {exc}") from exc
    if not already_active:
        writes.activate(entry.agent)


def _free_agents(
    writes: HostLocalWrites, agents: tuple[AgentConfig, ...]
) -> tuple[AgentConfig, ...]:
    """The Agents to activate, once no harness process of an earlier Host works for them."""
    wanted = tuple(
        entry for entry in agents if entry.activate and entry.agent not in writes.unstarted
    )
    refused = stop_old_harnesses(
        [entry.agent for entry in wanted], lambda agent: _reap_harness_process(writes, agent)
    )
    for agent, reason in refused.items():
        _leave_out(writes, agent, NotStarted(reason))
    return tuple(entry for entry in wanted if entry.agent not in refused)


def stop_old_harnesses(agents: Iterable[UUID], stop: Callable[[UUID], None]) -> dict[UUID, str]:
    """Stop the recorded harness process of each Agent, all at once. Returns why each Agent whose
    process could not be read or stopped must stay inactive."""

    def refusal(agent: UUID) -> str | None:
        try:
            stop(agent)
        except HarnessStillRunningError as exc:
            # Opening the session tries again, and says on the timeline why it cannot.
            _log.error("Agent %s: %s", agent, exc)
        except (Exception, SchemaVersionError) as exc:
            return f"its harness process could not be reaped: {exc}"
        return None

    with ThreadPoolExecutor(max_workers=_STOPS_AT_ONCE) as pool:
        results = {agent: pool.submit(refusal, agent) for agent in agents}
        return {
            agent: reason
            for agent, result in results.items()
            if (reason := result.result()) is not None
        }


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
    with writes.agent_gate(agent), AGENT_DB.read(database, timeout_s=node.timeout_s) as connection:
        yield connection
