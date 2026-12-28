"""A schedule engine over real databases in a temporary home, with a recorded sink and a set clock."""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import psutil

from base.clock import SYSTEM_TIMERS, Deadline, Timers
from base.db.sqlite.schema import ensure_database
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import (
    HostScheduleEngine,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import RunState
from meiva_meta_harness.agent_host.invocation.host_schedules.store import RunRow
from meiva_meta_harness.domain.inbox.host_write import MessageNotDeliveredError
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

OWNER = UUID("01936f7e-0000-7000-8000-000000000001")
T0 = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
# How long a test waits for a real script before it counts as stuck. A script starts a new Python at
# `WORKLOAD_NICE`, below the test itself, so on a busy machine its start alone can take seconds.
WAIT_S = 60.0


@dataclass
class Databases:
    root: Path
    frozen: set[UUID] = field(default_factory=set)
    agents: tuple[UUID, ...] = (OWNER,)

    def _path(self, agent: UUID | None) -> Path:
        return self.root / ("host.db" if agent is None else f"{agent}.db")

    @contextmanager
    def _open(self, path: Path) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(path, autocommit=True)) as conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            yield conn
            _ = conn.execute("COMMIT")

    def host_transaction(self, *, write: bool) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self._path(None))

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[sqlite3.Connection]:
        del write
        if agent in self.frozen:
            raise RuntimeError(f"agent {agent} is frozen for transfer")
        return self._open(self._path(agent))

    def active_agents(self) -> Iterable[UUID]:
        return self.agents


@dataclass
class Sink:
    sent: list[tuple[str, UUID, str, str]] = field(default_factory=list)
    # What a send to an agent raises; an agent not named here gets its messages.
    failing: dict[UUID, Exception] = field(default_factory=dict)
    # The receipt is lost: the inbox took the message and the sender is told it failed.
    lose_receipt: bool = False

    def _take(self, sender: str, target: UUID, key: str, content: str) -> None:
        if target in self.failing:
            raise self.failing[target]
        if all((sent[0], sent[2]) != (sender, key) for sent in self.sent):
            self.sent.append((sender, target, key, content))
        if self.lose_receipt:
            raise MessageNotDeliveredError("No receipt from machine air")

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        self._take(str(owner), target, key, content)

    def from_node(self, target: UUID, key: str, content: str) -> None:
        self._take("node", target, key, content)


@dataclass
class Clock:
    at: datetime = T0

    def __call__(self) -> datetime:
        return self.at


@dataclass
class Rig:
    engine: HostScheduleEngine
    databases: Databases
    sink: Sink
    clock: Clock


def make_rig(
    tmp_path: Path,
    agents: tuple[UUID, ...] = (OWNER,),
    *,
    timers: Timers = SYSTEM_TIMERS,
    control: ProcessControl = SYSTEM_PROCESS_CONTROL,
) -> Rig:
    databases = Databases(tmp_path, agents=agents)
    ensure_database(tmp_path / "host.db", HOST_DB, darwin=False, timeout_s=0)
    for agent in agents:
        AGENT_DB.ensure(tmp_path / f"{agent}.db", darwin=False, timeout_s=0)
    sink = Sink()
    clock = Clock()
    release = tmp_path / "release.py"
    _ = release.write_text("print('hello from the release')\n", encoding="utf-8")
    launch = ScriptLaunch(
        interpreter=Path(sys.executable),
        environ={"PATH": "/usr/bin:/bin"},
        homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
        node="mini",
        sdk_socket=tmp_path / "schedule.sock",
        work_root=tmp_path / "node-schedules",
        builtins=lambda: {"hello": release},
        agent_workspace=lambda agent: tmp_path / "workspaces" / str(agent),
    )
    engine = HostScheduleEngine(databases, sink, launch, clock, timers, control)
    engine.recover()
    return Rig(engine, databases, sink, clock)


def wait_until[T](look: Callable[[], T | None], stuck: Callable[[], str]) -> T:
    """What `look` finds, once it is not None; fails with `stuck()` after `WAIT_S`."""
    deadline = Deadline.after(SYSTEM_TIMERS, WAIT_S)
    while True:
        over = deadline.left() is None
        found = look()
        if found is not None:
            return found
        if over:
            raise AssertionError(f"after {WAIT_S:g}s: {stuck()}")
        time.sleep(0.02)


def exited(engine: HostScheduleEngine, scope: UUID | None, schedule_id: int) -> None:
    """Wait, without a tick, until the running script has ended."""
    [run, *_] = engine.runs(scope, schedule_id, limit=1)
    process = psutil.Process(run.pgid)
    _ = wait_until(
        lambda: process.status() == psutil.STATUS_ZOMBIE or None,
        lambda: f"the script did not end: {process}",
    )


def settled(engine: HostScheduleEngine, scope: UUID | None, schedule_id: int) -> RunRow:
    """Tick until the latest run of the schedule is over."""

    def latest() -> RunRow | None:
        runs = engine.runs(scope, schedule_id, limit=1)
        return runs[0] if runs else None

    def look() -> RunRow | None:
        _ = engine.tick()
        run = latest()
        return None if run is None or run.state is RunState.RUNNING else run

    def stuck() -> str:
        log = engine.log_file(scope, schedule_id)
        output = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else None
        return f"the run did not settle: {latest()}, output {output!r}"

    return wait_until(look, stuck)
