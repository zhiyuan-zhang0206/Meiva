from __future__ import annotations

import logging
import os
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import Final, Protocol
from uuid import UUID

from base.clock import Timers
from base.host.env.agent_env import (
    HOST_NAME_ENV,
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    SCHEDULE_ID_ENV,
    SCHEDULED_FOR_ENV,
)
from base.host.env.lifecycle import stop
from base.host.env.process_lifecycle import ProcessKind, spawn_plan
from base.host.env.processes import ProcessHomes, process_environment

from .builtins import BUILTIN_PREFIX
from .plan import FireDecision, RunObservation, RunState, decide_fire, settle_run
from .store import (
    NewSchedule,
    RunRow,
    ScheduleRow,
    advance_schedule,
    delete_schedule,
    due_schedules,
    finish_run,
    format_instant,
    insert_schedule,
    install_schedule_schema,
    next_due,
    read_schedule,
    read_schedules,
    recent_runs,
    running_runs,
    set_last_error,
    set_schedule_enabled,
    start_run,
)
from .triggers import advance, first_fire

_log = logging.getLogger(__name__)

# The node's own schedules (`host.db`); an agent's schedules are keyed by its UUID.
type ScheduleScope = UUID | None

# meiva:note
# How often every active agent's `agent.db` is read again for its earliest fire. The engine is
# the only writer of schedule rows and updates its index on its own writes, so this only picks
# up a database that arrived with its agent (a transfer in) or one that was frozen.
RESCAN: Final[timedelta] = timedelta(minutes=5)
_IDLE: Final[float] = 30.0
SCRIPT_FILE: Final[str] = "schedule.py"
LOG_FILE: Final[str] = "latest.log"
# How much of a failed run's output (`latest.log`) its error carries.
_FAILURE_TAIL_LINES: Final[int] = 20
_FAILURE_TAIL_BYTES: Final[int] = 2000


class ScheduleNotFoundError(LookupError): ...


# meiva:note
# The databases the engine reads and writes. `agent_transaction` holds the agent's custody: it
# raises when this host does not hold the agent or the agent is frozen for transfer.
class ScheduleDatabases(Protocol):
    def host_transaction(self, *, write: bool) -> AbstractContextManager[Connection]: ...

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[Connection]: ...

    def active_agents(self) -> Iterable[UUID]: ...


# meiva:note
# Where a fire's message goes. An AgentSchedule sends from its owner's outbox; a NodeSchedule
# hands the message to a local agent as `machine-schedule:<node>`. Both are idempotent by `key`,
# so a fire repeated after a crash before its cursor advanced delivers once.
class MessageSink(Protocol):
    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None: ...

    def from_node(self, target: UUID, key: str, content: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ScriptLaunch:
    interpreter: Path
    source_root: Path
    environ: Mapping[str, str]
    work_root: Path
    homes: ProcessHomes
    node: str
    sdk_socket: Path
    # The release's built-in scripts by name, for rows whose `script_ref` is `builtin:<name>`.
    builtins: Mapping[str, Path] = field(default_factory=dict[str, Path])


# A schedule process the host SDK should recognise: pid, schedule id, nominal slot.
type RegisterProcess = Callable[[int, int, datetime], None]


@dataclass(slots=True)
class _Run:
    process: subprocess.Popen[bytes]
    deadline: datetime


def _log_tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            _ = stream.seek(max(0, size - _FAILURE_TAIL_BYTES))
            raw = stream.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").strip().splitlines()
    return "\n".join(lines[-_FAILURE_TAIL_LINES:])


def operation_key(scope: ScheduleScope, schedule_id: int, nominal: datetime) -> str:
    owner = "node" if scope is None else str(scope)
    return f"schedule:{owner}:{schedule_id}:{format_instant(nominal)}"


# meiva:note
# `HostScheduleEngine` is the only writer of schedule rows on a host. `tick` fires what is due
# (one slot per schedule, catching up without replay), observes running scripts, and returns how
# long to sleep. Create/stop/start/delete/run-now from the CLI, web or SDK call it, so its index
# of earliest fires stays exact, and each such change calls `wake` so a sleeping tick loop runs
# again at once. A script run never outlives the host: `recover` (at start) and `stop` end every
# running run `interrupted`.
@dataclass
class HostScheduleEngine:
    databases: ScheduleDatabases
    sink: MessageSink
    launch: ScriptLaunch
    now: Callable[[], datetime]
    timers: Timers
    register_process: RegisterProcess | None = None
    wake: Callable[[], None] = field(default=lambda: None, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _due: dict[ScheduleScope, datetime | None] = field(default_factory=dict, init=False)
    _hold: dict[ScheduleScope, datetime] = field(default_factory=dict, init=False)
    _paused: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _runs: dict[tuple[int, datetime], _Run] = field(default_factory=dict, init=False)
    _rescan_at: datetime | None = field(default=None, init=False)

    # ---- lifecycle -------------------------------------------------------------------------

    def recover(self) -> None:
        now = self.now()
        with self.databases.host_transaction(write=True) as conn:
            for run in running_runs(conn):
                _ = stop(ProcessKind.SCHEDULE, run.pgid, timers=self.timers)
                finish_run(
                    conn,
                    run.schedule_id,
                    run.nominal_fire_at,
                    state=RunState.INTERRUPTED,
                    error="host restarted",
                    now=now,
                )

    def stop(self) -> None:
        with self._lock:
            runs = dict(self._runs)
            self._runs.clear()
        # A run never outlives the host: it ends `interrupted` whatever it was doing, so there is
        # no grace period to wait out.
        for run in runs.values():
            _ = stop(ProcessKind.SCHEDULE, run.process, timers=self.timers)
        now = self.now()
        with self.databases.host_transaction(write=True) as conn:
            for schedule_id, nominal in runs:
                finish_run(
                    conn,
                    schedule_id,
                    nominal,
                    state=RunState.INTERRUPTED,
                    error="host stopped",
                    now=now,
                )

    # ---- the tick --------------------------------------------------------------------------

    def tick(self) -> float:
        with self._lock:
            now = self.now()
            if self._rescan_at is None or now >= self._rescan_at:
                self._rescan(now)
            self._observe_runs(now)
            for scope, due in list(self._due.items()):
                held = self._hold.get(scope)
                if due is None or due > now or (held is not None and held > now):
                    continue
                self._fire_scope(scope, now)
            return self._sleep(self.now())

    def _sleep(self, now: datetime) -> float:
        heads = [due for due in self._due.values() if due is not None]
        if self._runs:
            heads.append(now + timedelta(seconds=1))
        if self._rescan_at is not None:
            heads.append(self._rescan_at)
        if not heads:
            return _IDLE
        return min(_IDLE, max(0.2, (min(heads) - now).total_seconds()))

    def _rescan(self, now: datetime) -> None:
        self._rescan_at = now + RESCAN
        self._hold.clear()
        self._paused.clear()
        due: dict[ScheduleScope, datetime | None] = {}
        with self.databases.host_transaction(write=False) as conn:
            due[None] = next_due(conn)
        for agent in self.databases.active_agents():
            try:
                with self.databases.agent_transaction(agent, write=False) as conn:
                    head = next_due(conn)
            except Exception as exc:
                _log.warning("Schedules of agent %s are unreadable: %s", agent, exc)
                self._paused[agent] = f"{type(exc).__name__}: {exc}"
                continue
            if head is not None:
                due[agent] = head
        self._due = due

    def _transaction(self, scope: ScheduleScope) -> AbstractContextManager[Connection]:
        if scope is None:
            return self.databases.host_transaction(write=True)
        return self.databases.agent_transaction(scope, write=True)

    def _fire_scope(self, scope: ScheduleScope, now: datetime) -> None:
        try:
            with self._transaction(scope) as conn:
                due = due_schedules(conn, now)
            for row in due:
                self._fire(scope, row, now)
            with self._transaction(scope) as conn:
                self._due[scope] = next_due(conn)
        except Exception as exc:
            _log.warning("Schedules of %s paused: %s", scope or "this node", exc)
            self._hold[scope] = now + RESCAN
            self._paused[scope] = f"{type(exc).__name__}: {exc}"

    def _fire(self, scope: ScheduleScope, row: ScheduleRow, now: datetime) -> None:
        nominal = row.next_fire_at
        if nominal is None:
            return
        running = any(key[0] == row.id for key in self._runs) if scope is None else False
        decision = decide_fire(next_fire_at=nominal, running=running, now=now)
        if decision is FireDecision.NOT_DUE:
            return
        error: str | None = None
        if decision is FireDecision.SKIP_OVERRUN:
            error = "overrun: the previous run was still running"
        else:
            try:
                self._deliver(scope, row, nominal, now)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                _log.warning("Schedule %s of %s refused: %s", row.id, scope or "node", error)
        with self._transaction(scope) as conn:
            advance_schedule(
                conn,
                row.id,
                next_fire_at=advance(row.trigger, nominal=nominal, now=now),
                fired_at=now if error is None else None,
                error=error,
                now=now,
            )

    def _deliver(
        self, scope: ScheduleScope, row: ScheduleRow, nominal: datetime, now: datetime
    ) -> None:
        if row.action == "message":
            if row.message is None or row.target_agent_uuid is None:
                raise ValueError("message schedule without message or target")
            target = UUID(row.target_agent_uuid)
            key = operation_key(scope, row.id, nominal)
            if scope is None:
                self.sink.from_node(target, key, row.message)
            else:
                self.sink.from_agent(scope, target, key, row.message)
            return
        if scope is not None:
            raise ValueError("an agent schedule cannot run a script")
        self._start_script(row, nominal, now)

    # ---- scripts ---------------------------------------------------------------------------

    def _script_text(self, row: ScheduleRow) -> str:
        if row.script_text is not None:
            return row.script_text
        ref = row.script_ref
        if ref is None or not ref.startswith(BUILTIN_PREFIX):
            raise ValueError(f"unsupported script reference: {ref!r}")
        script = self.launch.builtins.get(ref.removeprefix(BUILTIN_PREFIX))
        if script is None:
            raise ValueError(f"built-in {ref!r} is not in the running release")
        return script.read_text(encoding="utf-8")

    def _start_script(self, row: ScheduleRow, nominal: datetime, now: datetime) -> None:
        text = self._script_text(row)
        workdir = self.launch.work_root / str(row.id)
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = (workdir / SCRIPT_FILE).write_text(text, encoding="utf-8")
        environment = process_environment(
            ProcessKind.SCHEDULE,
            environ=self.launch.environ,
            homes=self.launch.homes,
            launch_facts={
                HOST_NAME_ENV: self.launch.node,
                HOST_SCHEDULE_SDK_SOCKET_ENV: str(self.launch.sdk_socket),
                "TZ": row.trigger.timezone,
                "PYTHONPATH": str(self.launch.source_root),
                SCHEDULE_ID_ENV: str(row.id),
                SCHEDULED_FOR_ENV: format_instant(nominal),
            },
        )
        with (workdir / LOG_FILE).open("wb") as log:
            process = subprocess.Popen(  # noqa: S603 - the interpreter and a fixed file name
                [str(self.launch.interpreter), SCRIPT_FILE],
                cwd=workdir,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=spawn_plan(ProcessKind.SCHEDULE).start_new_session,
            )
        try:
            with self.databases.host_transaction(write=True) as conn:
                start_run(conn, row.id, nominal, pgid=process.pid, now=now)
            if self.register_process is not None:
                self.register_process(process.pid, row.id, nominal)
        except BaseException:
            _ = stop(ProcessKind.SCHEDULE, process, timers=self.timers)
            raise
        self._runs[(row.id, nominal)] = _Run(process, now + timedelta(seconds=row.timeout_seconds))

    def _observe_runs(self, now: datetime) -> None:
        for key, run in list(self._runs.items()):
            returncode = run.process.poll()
            verdict = settle_run(
                RunObservation(
                    group_alive=returncode is None,
                    past_deadline=now >= run.deadline,
                    host_restarted=False,
                    returncode=returncode,
                )
            )
            if verdict is None:
                continue
            # The leader is gone or past its deadline: nothing of the run outlives it.
            _ = stop(ProcessKind.SCHEDULE, run.process, timers=self.timers)
            del self._runs[key]
            failed = verdict.state is RunState.FAILED
            error = self._failure(key[0], verdict.error or "failed") if failed else verdict.error
            with self.databases.host_transaction(write=True) as conn:
                finish_run(conn, key[0], key[1], state=verdict.state, error=error, now=now)
                if failed and error is not None:
                    set_last_error(conn, key[0], error=error, now=now)

    # meiva:note
    # A failed run's error carries the end of what the script printed (its traceback goes to
    # `latest.log`), bounded, so `meiva schedules get` and `runs` show the real cause and the
    # host log names it too, not only an exit status.
    def _failure(self, schedule_id: int, verdict: str) -> str:
        tail = _log_tail(self.launch.work_root / str(schedule_id) / LOG_FILE)
        error = verdict if not tail else f"{verdict}: {tail}"
        _log.warning("Schedule %s run failed: %s", schedule_id, error)
        return error

    def running_slot(self, pid: int) -> tuple[int, datetime] | None:
        with self._lock:
            for key, run in self._runs.items():
                if run.process.pid == pid:
                    return key
        return None

    # ---- the one write path for every front end ---------------------------------------------

    def read(self, scope: ScheduleScope, schedule_id: int) -> ScheduleRow:
        with self._read(scope) as conn:
            row = read_schedule(conn, schedule_id)
        if row is None:
            raise ScheduleNotFoundError(f"Unknown schedule_id: {schedule_id}")
        return row

    def _read(self, scope: ScheduleScope) -> AbstractContextManager[Connection]:
        if scope is None:
            return self.databases.host_transaction(write=False)
        return self.databases.agent_transaction(scope, write=False)

    # The schedules of one scope and, for the node, the ids with a run still running.
    # meiva:note
    # Why a whole scope is not firing (its database is frozen for a transfer, not held by this
    # host, or unreadable), or None. Its rows cannot record `last_error` while the database is
    # not writable, so the front ends show this reason on each of them.
    def paused(self, scope: ScheduleScope) -> str | None:
        with self._lock:
            return self._paused.get(scope)

    def snapshot(self, scope: ScheduleScope) -> tuple[tuple[ScheduleRow, ...], frozenset[int]]:
        with self._read(scope) as conn:
            rows = read_schedules(conn)
            running = (
                frozenset(run.schedule_id for run in running_runs(conn))
                if scope is None
                else frozenset[int]()
            )
        return rows, running

    def runs(self, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
        with self.databases.host_transaction(write=False) as conn:
            return recent_runs(conn, schedule_id, limit=limit)

    def create(self, scope: ScheduleScope, new: NewSchedule) -> ScheduleRow:
        if scope is not None and new.action != "message":
            raise ValueError("an agent schedule only delivers a message")
        with self._lock, self._transaction(scope) as conn:
            if scope is not None:
                install_schedule_schema(conn)
            schedule_id = insert_schedule(conn, new, now=self.now())
            self._due[scope] = next_due(conn)
            row = read_schedule(conn, schedule_id)
        if row is None:
            raise RuntimeError("created schedule is unreadable")
        self.wake()
        return row

    def set_enabled(self, scope: ScheduleScope, schedule_id: int, *, enabled: bool) -> ScheduleRow:
        with self._lock, self._transaction(scope) as conn:
            row = read_schedule(conn, schedule_id)
            if row is None:
                raise ScheduleNotFoundError(f"Unknown schedule_id: {schedule_id}")
            now = self.now()
            upcoming = first_fire(row.trigger, now=now) if enabled else None
            if enabled and row.trigger.kind == "at" and upcoming is not None and upcoming < now:
                upcoming = now
            set_schedule_enabled(conn, schedule_id, next_fire_at=upcoming, now=now)
            self._due[scope] = next_due(conn)
            updated = read_schedule(conn, schedule_id)
        if updated is None:
            raise RuntimeError("updated schedule is unreadable")
        self.wake()
        return updated

    def delete(self, scope: ScheduleScope, schedule_id: int) -> None:
        with self._lock, self._transaction(scope) as conn:
            if not delete_schedule(conn, schedule_id):
                raise ScheduleNotFoundError(f"Unknown schedule_id: {schedule_id}")
            self._due[scope] = next_due(conn)

    # meiva:note
    # Fire once now, outside the schedule's own slots: the cursor does not move. The slot is the
    # current instant, so its operation key never collides with a scheduled one.
    def run_now(self, scope: ScheduleScope, schedule_id: int) -> ScheduleRow:
        with self._lock:
            row = self.read(scope, schedule_id)
            if any(key[0] == schedule_id for key in self._runs) and scope is None:
                raise ValueError(f"schedule {schedule_id} is already running")
            now = self.now()
            self._deliver(scope, row, now, now)
            self.wake()
            return self.read(scope, schedule_id)
