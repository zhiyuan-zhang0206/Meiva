# meiva:note
# The `HostScheduleEngine` inside the host process (docs/decisions/agents/scheduling/
# 2026-12-18-host-schedule-engine.md). This module is the composition of the engine's ports over
# the host's databases and delivery: where a schedule row is read and written, where a fire's
# message goes, and the environment a script run gets. It also runs the one-time import of the
# legacy schedule tables at host start, before any writer, and the engine task.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    machine_schedule_principal,
)
from base.daemon.health import RouteHandler
from base.daemon.schedules.builtin_schedules import BuiltinSchedule, load_manifest
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.atomic_io import write_text_atomic
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SCHEDULE_SDK_SOCKET_ENV
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules import (
    Builtin,
    HostScheduleEngine,
    HostSchedulesService,
    ScriptLaunch,
    import_legacy_schedules,
    pending_import,
    read_import_failures,
    reconcile_builtins,
)

from ..peer.listener import PeerRoute
from ..peer.peer_worker import PeerWorker
from ..registry.host_registry import HostRegistry
from ..registry_store import agent_entry_json, without_retired_node_config

_log = logging.getLogger(__name__)

# Where a node schedule's script runs, under the host's state directory.
WORK_DIRECTORY = "node-schedules"
_RETRY_S = 5.0
_MANIFEST: Final = Path("schedules") / "manifest.json"
_STOP_POLL_S = 1.0
# Beside `host.json`, the copy its first rewrite without the retired keys keeps.
BACKUP_SUFFIX: Final = ".pre-schedule-import"
_OBJECT = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[tuple[str, str]])


# meiva:note
# What a schedule script is launched with: the host's allowlisted schedule environment
# (`MEIVA_HOME`, `MEIVA_MACHINE_NAME`, the provider variables a script needs), the interpreter of
# the running host and the code tree it loaded (`LoadedCommit.source_root`). A release venv is
# built without the project installed, so the engine puts `source_root` on the child's
# `PYTHONPATH`.
@dataclass(frozen=True, slots=True)
class ScheduleLaunch:
    interpreter: Path
    environment: Mapping[str, str]
    source_root: Path


def script_launch(
    launch: ScheduleLaunch,
    *,
    sdk_socket: Path,
    home: Path,
    builtins: Sequence[BuiltinSchedule] = (),
) -> ScriptLaunch:
    environment = dict(launch.environment)
    environment[HOST_SCHEDULE_SDK_SOCKET_ENV] = str(sdk_socket)
    scripts = launch.source_root / _MANIFEST.parent
    return ScriptLaunch(
        interpreter=launch.interpreter,
        source_root=launch.source_root,
        environment=environment,
        work_root=home / "state" / WORK_DIRECTORY,
        builtins={builtin.name: scripts / builtin.script for builtin in builtins},
    )


# The built-in schedules of the code tree the host loaded, not of whichever checkout imported it.
def release_builtins(launch: ScheduleLaunch) -> tuple[BuiltinSchedule, ...]:
    return load_manifest(launch.source_root / _MANIFEST)


# meiva:note
# At host start, before the engine, `host.db`'s built-in rows are made to match the release
# (`host_schedules/builtins.py`). A built-in created now takes the host's system zone; on a host
# whose zone has no IANA name nothing is created, and the log says why.
def reconcile_builtins_at_start(
    writes: HostLocalWrites,
    builtins: Sequence[BuiltinSchedule],
    *,
    timezone: str | None,
    now: datetime,
) -> None:
    if timezone is None:
        _log.warning("Built-in schedules not reconciled: the system zone has no IANA name")
        return
    declared = [
        Builtin(
            builtin.name,
            builtin.description,
            builtin.trigger_kind,
            builtin.cron_expr,
            builtin.interval_seconds,
            builtin.timeout_seconds,
        )
        for builtin in builtins
    ]
    node = writes.node
    with (
        node.commit_gate,
        write_transaction(node.node_database, darwin=node.darwin, timeout_s=node.timeout_s) as conn,
    ):
        done = reconcile_builtins(conn, declared, timezone=timezone, now=now)
    if done.kept:
        _log.warning(
            "Built-in schedules no longer in the release were kept because they are enabled or "
            "have run; stop and delete them: %s",
            list(done.kept),
        )
    if done.created or done.resynced or done.deleted:
        _log.info(
            "Built-in schedules: created %s (disabled), resynced %s, deleted %s",
            list(done.created),
            list(done.resynced),
            list(done.deleted),
        )


# meiva:note
# The engine's database port over `HostLocalWrites`. The node's schedules are `host.db` under the
# host's commit gate. An agent's schedules are its `agent.db` through the custody-checked
# connection: it raises unless this host holds the agent, and a write raises while the agent is
# frozen for transfer.
@dataclass(frozen=True, slots=True)
class HostScheduleDatabases:
    writes: HostLocalWrites
    active: Callable[[], Iterable[UUID]]

    @contextmanager
    def node_transaction(self, *, write: bool) -> Generator[sqlite3.Connection]:
        node = self.writes.node
        with node.commit_gate:
            if write:
                with write_transaction(
                    node.node_database, darwin=node.darwin, timeout_s=node.timeout_s
                ) as conn:
                    yield conn
            else:
                with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
                    yield conn

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[sqlite3.Connection]:
        return self.writes.schedule_connection(agent, write=write)

    def active_agents(self) -> tuple[UUID, ...]:
        return tuple(self.active())


# meiva:note
# Where a fire's message goes, on the path agent-to-agent messages take. An AgentSchedule
# enqueues into its owner's outbox; a NodeSchedule (and a node schedule script's send) into the
# node's own outbox in `host.db`, as `machine-schedule:<node>`. Either outbox delivers to a local
# agent here or to the host that runs a remote one, once per operation key. A host without
# message delivery (no peers and no managed agents) accepts a node message for a local agent
# directly and refuses any other target, which the schedule records as its `last_error`.
@dataclass(frozen=True, slots=True)
class HostScheduleSink:
    writes: HostLocalWrites
    delivery: AgentMessageDelivery | None

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        if self.delivery is None:
            raise RuntimeError("this host has no agent message delivery")
        _ = self.delivery.enqueue(owner, target, OperationKey(key), content, kind="chat")

    def from_node(self, target: UUID, key: str, content: str) -> None:
        if self.delivery is not None:
            _ = self.delivery.enqueue_from_node(target, OperationKey(key), content)
            return
        node = self.writes.node.local_node
        _, route, _ = self.writes.read_route_snapshot(target)
        if route.host_node != node:
            raise NotCurrentHostError(
                f"agent {target} is hosted on {route.host_node}; this host has no peer delivery"
            )
        _ = self.writes.accept(
            InboundRequest(
                target,
                route.generation,
                machine_schedule_principal(node),
                OperationKey(key),
                "chat",
                content,
            )
        )


# meiva:note
# The first start after the switch: the legacy schedule tables of `host.db` and of every local
# `agent.db` become `schedules` rows, once. It runs before any writer starts. A later start only
# tries again the `agent.db` files an earlier start could not import, which is none on a host
# whose import went through.
def import_legacy_if_due(
    writes: HostLocalWrites,
    *,
    home: Path,
    legacy_workspace: Path | None,
    now: datetime,
) -> None:
    node = writes.node
    pending = pending_import(node.node_database)
    if pending is None:
        return
    agents: list[tuple[UUID, Path]] = []
    if pending.first:
        for database in sorted(node.agent_state_dir.glob("*/agent.db")):
            try:
                agents.append((UUID(database.parent.name), database))
            except ValueError:
                _log.warning("Ignoring %s: its directory is not an agent id", database)
    else:
        agents = [
            (agent, node.agent_state_dir / str(agent) / "agent.db")
            for agent in sorted(pending.failed, key=str)
        ]
    import_legacy_schedules(
        node.node_database,
        node.local_node,
        agents,
        legacy_workspace=legacy_workspace,
        work_root=home / "state" / WORK_DIRECTORY,
        darwin=node.darwin,
        now=now,
    )


# meiva:note
# The first start after the switch also drops the retired schedule and Agent setting keys
# (`registry_store.py`) from `host.json` and the registry bodies, after the import above has read
# them. This file is the one temporary writer of `host.json`; the three functions
# below are deleted once every host has started this release.
def strip_host_json(path: Path) -> bool:
    """Rewrite `host.json` without the retired keys, keeping a copy; whether it changed."""
    raw = path.read_bytes()
    document = _OBJECT.validate_json(raw)
    kept = without_retired_node_config(document)
    if kept == document:
        return False
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup.exists():
        _ = shutil.copy2(path, backup)
    body = _OBJECT.dump_json(kept, indent=2).decode() + "\n"
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)
    return True


def strip_registry_entries(conn: sqlite3.Connection, *, recorded_at: str) -> int:
    """Drop the retired keys from every stored Agent entry; the rows changed."""
    rows = _ROWS.validate_python(
        object_of(conn.execute("SELECT agent_uuid, entry_json FROM host_agent_registry").fetchall),
        strict=True,
    )
    changed = 0
    for agent, body in rows:
        kept = agent_entry_json(body)
        if kept == body:
            continue
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = ?, updated_at = ? WHERE agent_uuid = ?",
            (kept, recorded_at, agent),
        )
        changed += 1
    return changed


def strip_retired_config(registry: HostRegistry, config_path: Path | None) -> None:
    host_json = False if config_path is None else strip_host_json(config_path)
    with registry.write() as conn:
        entries = strip_registry_entries(conn, recorded_at=registry.recorded_at())
    if host_json or entries:
        _log.info(
            "Dropped the retired configuration keys: host.json=%s, registry entries=%d",
            host_json,
            entries,
        )


# meiva:note
# The engine's one task: recover once, then tick and sleep as long as the engine says, or until
# the host stops or a change (create, start, stop, run-now) wakes it. A tick that cannot reach a
# database is logged and retried; a script run never outlives the host, so stopping the engine
# ends every run it still has.
async def run_schedule_engine(engine: HostScheduleEngine, stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def wake() -> None:
        _ = loop.call_soon_threadsafe(changed.set)

    engine.wake = wake
    await asyncio.to_thread(engine.recover)
    try:
        while not stop.is_set():
            changed.clear()
            try:
                seconds = await asyncio.to_thread(engine.tick)
            except (OSError, sqlite3.Error) as exc:
                _log.warning("Schedule tick failed: %s", exc)
                seconds = _RETRY_S
            await _wait_any(stop, changed, timeout=seconds)
    finally:
        await asyncio.shield(asyncio.to_thread(engine.stop))


# Sleep until the deadline or a wake, looking at `stop` at least once a second.
async def _wait_any(stop: asyncio.Event, changed: asyncio.Event, *, timeout: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not stop.is_set() and not changed.is_set():
        left = deadline - loop.time()
        if left <= 0:
            return
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(changed.wait(), timeout=min(left, _STOP_POLL_S))


# meiva:note
# The CLI and web routes of the schedule engine, and the peer route another member's request
# arrives on.
def _nothing_undelivered(_source: UUID | None) -> tuple[tuple[UUID, int, str | None], ...]:
    return ()


def build_schedule_service(
    writes: HostLocalWrites,
    node: str,
    engine: HostScheduleEngine,
    home: Path,
    now: Callable[[], datetime],
    peer: PeerWorker | None,
    *,
    agents: Callable[[], Sequence[UUID]],
    agent_alias: Callable[[UUID], int | None],
    delivery: AgentMessageDelivery | None = None,
) -> tuple[dict[tuple[str, str], RouteHandler], tuple[PeerRoute, ...]]:
    service = HostSchedulesService(
        node=node,
        read_trust=writes.read_membership_snapshot,
        clock=now,
        engine=engine,
        agent_state_dir=writes.node.agent_state_dir,
        work_root=home / "state" / WORK_DIRECTORY,
        agents=agents,
        agent_alias=agent_alias,
        import_failures=partial(read_import_failures, writes.node.node_database),
        undelivered=_nothing_undelivered if delivery is None else delivery.pending,
    ).with_peer(
        None if peer is None else peer.exchange,
        frozenset() if peer is None or peer.endpoints is None else frozenset(peer.endpoints),
    )
    if service.peer is None:
        return service.routes(), ()
    path, handler, limit = service.peer.route_spec()
    return service.routes(), (PeerRoute(path, handler, limit),)
