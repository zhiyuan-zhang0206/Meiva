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
import sqlite3
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    machine_schedule_principal,
)
from base.daemon.health import RouteHandler
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.env.agent_env import HOST_SCHEDULE_SDK_SOCKET_ENV
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
    ScriptLaunch,
    import_due,
    import_legacy_schedules,
)

from .peer.listener import PeerRoute
from .peer.peer_worker import PeerWorker
from .registry.host_registry import HostRegistry
from .retired_schedule_config import strip_host_json, strip_registry_entries

_log = logging.getLogger(__name__)

# Where a node schedule's script runs, under the host's state directory.
WORK_DIRECTORY = "node-schedules"
_RETRY_S = 5.0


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


def script_launch(launch: ScheduleLaunch, *, sdk_socket: Path, home: Path) -> ScriptLaunch:
    environment = dict(launch.environment)
    environment[HOST_SCHEDULE_SDK_SOCKET_ENV] = str(sdk_socket)
    return ScriptLaunch(
        interpreter=launch.interpreter,
        source_root=launch.source_root,
        environment=environment,
        work_root=home / "state" / WORK_DIRECTORY,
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
# Where a fire's message goes. An AgentSchedule enqueues into its owner's outbox, which delivers
# to a local or remote agent. A NodeSchedule is accepted by the local target as
# `machine-schedule:<node>`; a target another host serves is refused, so the schedule records
# the refusal as its `last_error`.
@dataclass(frozen=True, slots=True)
class HostScheduleSink:
    writes: HostLocalWrites
    delivery: AgentMessageDelivery | None

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        if self.delivery is None:
            raise RuntimeError("this host has no agent message delivery")
        _ = self.delivery.enqueue(owner, target, OperationKey(key), content, kind="chat")

    def from_node(self, target: UUID, key: str, content: str) -> None:
        node = self.writes.node.local_node
        _, route, _ = self.writes.read_route_snapshot(target)
        if route.host_node != node:
            raise NotCurrentHostError(
                f"agent {target} is hosted on {route.host_node}; a node schedule only reaches "
                f"agents on {node}"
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
# `agent.db` become `schedules` rows, once. It runs before any writer starts. A `host.db` without
# a legacy table has nothing to import, which is every later start.
def import_legacy_if_due(
    writes: HostLocalWrites,
    *,
    home: Path,
    legacy_workspace: Path | None,
    now: datetime,
) -> None:
    node = writes.node
    if not import_due(node.node_database):
        return
    agents: list[tuple[UUID, Path]] = []
    for database in sorted(node.agent_state_dir.glob("*/agent.db")):
        try:
            agents.append((UUID(database.parent.name), database))
        except ValueError:
            _log.warning("Ignoring %s: its directory is not an agent id", database)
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
# The first start after the switch also drops the retired schedule keys from `host.json` and the
# registry bodies (`retired_schedule_config.py`), after the import above has read them.
def strip_retired_schedule_config(registry: HostRegistry, config_path: Path | None) -> None:
    host_json = False if config_path is None else strip_host_json(config_path)
    with registry.write() as conn:
        entries = strip_registry_entries(conn, recorded_at=registry.recorded_at())
    if host_json or entries:
        _log.info(
            "Dropped the retired schedule keys: host.json=%s, registry entries=%d",
            host_json,
            entries,
        )


# meiva:note
# The engine's one task: recover once, then tick and sleep as long as the engine says, or until
# the host stops. A tick that cannot reach a database is logged and retried; a script run never
# outlives the host, so stopping the engine ends every run it still has.
async def run_schedule_engine(engine: HostScheduleEngine, stop: asyncio.Event) -> None:
    await asyncio.to_thread(engine.recover)
    try:
        while not stop.is_set():
            try:
                seconds = await asyncio.to_thread(engine.tick)
            except (OSError, sqlite3.Error) as exc:
                _log.warning("Schedule tick failed: %s", exc)
                seconds = _RETRY_S
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=seconds)
    finally:
        await asyncio.shield(asyncio.to_thread(engine.stop))


# meiva:note
# The CLI and web routes of the schedule engine, and the peer route another member's request
# arrives on.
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
    ).with_peer(
        None if peer is None else peer.exchange,
        frozenset() if peer is None or peer.endpoints is None else frozenset(peer.endpoints),
    )
    if service.peer is None:
        return service.routes(), ()
    path, handler, limit = service.peer.route_spec()
    return service.routes(), (PeerRoute(path, handler, limit),)
