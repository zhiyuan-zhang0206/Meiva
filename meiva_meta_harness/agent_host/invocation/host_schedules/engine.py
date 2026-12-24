from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Final, NamedTuple, Protocol
from uuid import UUID

import psutil

from base.clock import Timers
from base.host.env.agent_env import (
    AGENT_ID_ENV,
    HOST_NAME_ENV,
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    SCHEDULE_ID_ENV,
    SCHEDULED_FOR_ENV,
)
from base.host.env.lifecycle import stop
from base.host.env.process_lifecycle import ProcessKind, spawn_plan
from base.host.env.processes import ProcessHomes, process_environment
from base.native_process.ownership import OwnedProcess

from .builtins import BUILTIN_PREFIX
from .plan import FireDecision, RunObservation, RunState, decide_fire, settle_run
from .run_files import claimed_process, clear_claim, write_claim
from .run_records import AgentRuns, MachineRuns, RunRecords
from .store import (
    NewSchedule,
    RunRow,
    ScheduleRow,
    advance_schedule,
    delete_schedule,
    due_schedules,
    format_instant,
    insert_schedule,
    next_due,
    read_schedule,
    read_schedules,
    set_last_error,
    set_schedule_enabled,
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
SCRIPT_FILE: Final[str] = "run.py"
LOG_FILE: Final[str] = "latest.log"
# Where an agent's scripts run, under its workspace.
AGENT_WORK_DIRECTORY: Final[str] = "schedules"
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
# Where a fire's message goes. An AgentSchedule sends as its owner, a NodeSchedule as
# `machine-schedule:<node>`; each raises when the target's inbox did not take it. Both are
# idempotent by `key`, so a fire repeated after a crash before its cursor advanced delivers once.
class MessageSink(Protocol):
    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None: ...

    def from_node(self, target: UUID, key: str, content: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ScriptLaunch:
    interpreter: Path
    environ: Mapping[str, str]
    work_root: Path
    homes: ProcessHomes
    node: str
    sdk_socket: Path
    # The workspace an agent is registered with now; raises `LookupError` for an unknown agent.
    agent_workspace: Callable[[UUID], Path]
    # Reads the release's built-in scripts by name, for rows whose `script_ref` is
    # `builtin:<name>`. Read at each fire, so a list that cannot be read fails only such a fire.
    builtins: Callable[[], Mapping[str, Path]] = field(default=dict[str, Path])


# One script run: the agent that owns the schedule (None for the node's), its id and its slot.
class ScheduleRun(NamedTuple):
    owner: UUID | None
    schedule_id: int
    nominal: datetime


# Tells the host SDK which process a run is.
type RegisterProcess = Callable[[int, ScheduleRun], None]


@dataclass(slots=True)
class _Run:
    record: RunRow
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


def _failure_notice(schedule_id: int, name: str, error: str) -> str:
    log = f"{AGENT_WORK_DIRECTORY}/{schedule_id}/{LOG_FILE}"
    return (
        f"The script of your schedule {schedule_id} ({name}) failed: {error}\n\n"
        f"Its output is in {log} in your workspace. The schedule keeps its times. You are not "
        "told of further failures until a run succeeds."
    )


def operation_key(scope: ScheduleScope, schedule_id: int, nominal: datetime) -> str:
    owner = "node" if scope is None else str(scope)
    return f"schedule:{owner}:{schedule_id}:{format_instant(nominal)}"


class _WorkerLock:
    """The engine's lock, for worker threads only. A fire holds it while it waits for the event loop
    to deliver, so a wait for it on that loop would stop the whole Host; it raises instead."""

    def __init__(self) -> None:
        self._lock: threading.RLock = threading.RLock()

    def __enter__(self) -> None:
        try:
            _ = asyncio.get_running_loop()
        except RuntimeError:
            _ = self._lock.acquire()
            return
        raise RuntimeError("the schedule engine is called from a worker thread, not the event loop")

    def __exit__(self, *_error: object) -> None:
        self._lock.release()


# meiva:note
# `HostScheduleEngine` is the only writer of schedule rows on a host. `tick` fires what is due
# (one slot per schedule, catching up without replay), observes running scripts, and returns how
# long to sleep. Create/stop/start/delete/run-now from the CLI, web or SDK call it, so its index
# of earliest fires stays exact, and each such change calls `wake` so a sleeping tick loop runs
# again at once. A script run never outlives the host: `recover` (at start) and `stop` end every
# running run `interrupted`. A failing script of an agent wakes its owner once: the next notice
# comes only after a run succeeded.
@dataclass
class HostScheduleEngine:
    databases: ScheduleDatabases
    sink: MessageSink
    launch: ScriptLaunch
    now: Callable[[], datetime]
    timers: Timers
    register_process: RegisterProcess | None = None
    wake: Callable[[], None] = field(default=lambda: None, repr=False)
    _lock: _WorkerLock = field(default_factory=_WorkerLock, init=False, repr=False)
    _due: dict[ScheduleScope, datetime | None] = field(default_factory=dict, init=False)
    _hold: dict[ScheduleScope, datetime] = field(default_factory=dict, init=False)
    _paused: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _runs: dict[ScheduleRun, _Run] = field(default_factory=dict, init=False)
    # The failing schedules whose owner was told, also while `runs.json` cannot be written.
    _told: set[tuple[ScheduleScope, int]] = field(
        default_factory=set[tuple[ScheduleScope, int]], init=False
    )
    # Why the runs an earlier host left in a scope are not ended yet. Such a scope starts no
    # script: the earlier run of the same schedule may still be alive.
    _unrecovered: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _recovered: bool = field(default=False, init=False)
    _rescan_at: datetime | None = field(default=None, init=False)

    # ---- lifecycle -------------------------------------------------------------------------

    def recover(self) -> None:
        """End what an earlier host left running, before anything else here starts a script. A scope
        that cannot be read now is left for the next rescan or its next script, whichever comes
        first, and holds up no other scope."""
        with self._lock:
            self._recovered = True
            scopes = (None, *self.databases.active_agents())
            self._unrecovered = dict.fromkeys(scopes, "not looked at yet")
            self._rescan_at = None
            self._recover_rest()

    def _recover_rest(self) -> None:
        for scope in tuple(self._unrecovered):
            try:
                self._recover_scope(scope)
            except Exception as exc:
                self._unrecovered[scope] = f"{type(exc).__name__}: {exc}"
                _log.warning("Script runs of %s are not recovered: %s", scope or "this node", exc)
            else:
                del self._unrecovered[scope]

    # meiva:note
    # A run of an earlier host is ended only if its claim proves the process is still that run:
    # after a reboot, or on another machine, the same pid is somebody else's.
    def _recover_scope(self, scope: ScheduleScope) -> None:
        try:
            records = self._records(scope)
        except LookupError:
            # An Agent without a workspace here, such as a cloud session, never ran a script here.
            return
        for directory in records.root.glob("*/"):
            pid = claimed_process(directory, self.launch.node)
            if pid is not None:
                _ = stop(ProcessKind.SCHEDULE, pid, timers=self.timers)
            clear_claim(directory)
        for run in records.running():
            self._record_end(scope, run, RunState.INTERRUPTED, "host restarted")

    def stop(self) -> None:
        with self._lock:
            self._interrupt(list(self._runs), "host stopped")

    # meiva:note
    # Stop running an agent's schedules here, before it is frozen to move to another host. The
    # schedules and their directories move with it and go on there.
    def release(self, agent: UUID) -> None:
        with self._lock:
            _ = self._due.pop(agent, None)
            _ = self._unrecovered.pop(agent, None)
            self._interrupt([slot for slot in self._runs if slot.owner == agent], "agent moved")
            # Its directory says whether it was told; it may succeed elsewhere and come back.
            self._told = {told for told in self._told if told[0] != agent}

    # A run never outlives the host: it ends `interrupted` whatever it was doing, so there is no
    # grace period to wait out.
    def _interrupt(self, slots: Iterable[ScheduleRun], reason: str) -> None:
        for slot in slots:
            run = self._runs.pop(slot)
            _ = stop(ProcessKind.SCHEDULE, run.process, timers=self.timers)
            self._finish(slot.owner, run.record, RunState.INTERRUPTED, reason)

    # ---- the tick --------------------------------------------------------------------------

    def tick(self) -> float:
        with self._lock:
            if not self._recovered:
                self.recover()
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

    def trouble(self) -> str | None:
        """What holds schedules back now, one reason for each scope; the others go on."""
        with self._lock:
            held = {**self._paused, **self._unrecovered}
        return "; ".join(f"{scope or 'this node'}: {why}" for scope, why in held.items()) or None

    def reload(self) -> None:
        """Read every schedule again now: rows changed that this engine did not write."""
        with self._lock:
            self._rescan_at = None
        self.wake()

    def _rescan(self, now: datetime) -> None:
        self._recover_rest()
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
        # Only now: a rescan that failed is due again at the next tick.
        self._rescan_at = now + RESCAN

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
        running = self._is_running(scope, row.id)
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
                if row.action == "script":
                    self._tell_owner(ScheduleRun(scope, row.id, nominal), row.name, error)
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
        self._start_script(ScheduleRun(scope, row.id, nominal), row, now)

    # ---- scripts ---------------------------------------------------------------------------

    def _script_text(self, row: ScheduleRow) -> str:
        if row.script_text is not None:
            return row.script_text
        ref = row.script_ref
        if ref is None or not ref.startswith(BUILTIN_PREFIX):
            raise ValueError(f"unsupported script reference: {ref!r}")
        script = self.launch.builtins().get(ref.removeprefix(BUILTIN_PREFIX))
        if script is None:
            raise ValueError(f"built-in {ref!r} is not in the running release")
        return script.read_text(encoding="utf-8")

    def _records(self, scope: ScheduleScope) -> RunRecords:
        if scope is None:
            return MachineRuns(self.launch.work_root, self.databases)
        return self._agent_runs(scope)

    def _agent_runs(self, owner: UUID) -> AgentRuns:
        return AgentRuns(self.workspace(owner) / AGENT_WORK_DIRECTORY)

    def _directory(self, scope: ScheduleScope, schedule_id: int) -> Path:
        return self._records(scope).root / str(schedule_id)

    def _environment(self, slot: ScheduleRun, row: ScheduleRow) -> dict[str, str]:
        facts = {
            HOST_NAME_ENV: self.launch.node,
            HOST_SCHEDULE_SDK_SOCKET_ENV: str(self.launch.sdk_socket),
            "TZ": row.trigger.timezone,
            SCHEDULE_ID_ENV: str(row.id),
            SCHEDULED_FOR_ENV: format_instant(slot.nominal),
        }
        if slot.owner is not None:
            # An agent's script calls the SDK as its owner; its messages name the schedule.
            facts[AGENT_ID_ENV] = str(slot.owner)
            facts[HOST_SDK_SOCKET_ENV] = str(self.launch.sdk_socket)
        return process_environment(
            ProcessKind.SCHEDULE,
            environ=self.launch.environ,
            homes=self.launch.homes,
            launch_facts=facts,
        )

    def _require_recovered(self, scope: ScheduleScope) -> None:
        if not self._recovered:
            self.recover()
        if scope in self._unrecovered:
            self._recover_rest()
        if (reason := self._unrecovered.get(scope)) is not None:
            raise RuntimeError(f"the script runs of an earlier host are not ended yet: {reason}")

    def _start_script(self, slot: ScheduleRun, row: ScheduleRow, now: datetime) -> None:
        self._require_recovered(slot.owner)
        text = self._script_text(row)
        workdir = self._directory(slot.owner, row.id)
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = (workdir / SCRIPT_FILE).write_text(text, encoding="utf-8")
        # An agent's script may import modules it keeps beside it.
        isolated = ("-I",) if slot.owner is None else ()
        with (workdir / LOG_FILE).open("wb") as log:
            process = subprocess.Popen(  # noqa: S603 - the interpreter and a fixed file name
                [str(self.launch.interpreter), *isolated, "-B", SCRIPT_FILE],
                cwd=workdir,
                env=self._environment(slot, row),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=spawn_plan(ProcessKind.SCHEDULE).start_new_session,
            )
        try:
            # A process that is already gone needs no claim.
            with suppress(psutil.NoSuchProcess):
                birth = OwnedProcess.capture(psutil.Process(process.pid))
                write_claim(workdir, self.launch.node, birth)
            record = RunRow(row.id, slot.nominal, RunState.RUNNING, process.pid, now, None, None)
            self._records(slot.owner).start(record)
            if self.register_process is not None:
                self.register_process(process.pid, slot)
        except BaseException:
            _ = stop(ProcessKind.SCHEDULE, process, timers=self.timers)
            raise
        self._runs[slot] = _Run(record, process, now + timedelta(seconds=row.timeout_seconds))

    def _finish(
        self, scope: ScheduleScope, run: RunRow, state: RunState, error: str | None
    ) -> None:
        try:
            self._record_end(scope, run, state, error)
        except (LookupError, OSError, SQLiteError) as exc:
            _log.warning("The end of a run of schedule %s is lost: %s", run.schedule_id, exc)

    def _record_end(
        self, scope: ScheduleScope, run: RunRow, state: RunState, error: str | None
    ) -> None:
        records = self._records(scope)
        records.finish(replace(run, state=state, error=error, finished_at=self.now()))
        clear_claim(records.root / str(run.schedule_id))

    def _observe_runs(self, now: datetime) -> None:
        for slot, run in list(self._runs.items()):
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
            del self._runs[slot]
            failed = verdict.state is RunState.FAILED
            error = self._failure(slot, verdict.error or "failed") if failed else verdict.error
            self._finish(slot.owner, run.record, verdict.state, error)
            self._settle(slot, error, now)

    # meiva:note
    # Every settled run writes its schedule's row, a success too: the write is what the listings of
    # an `agent.db` notice, since an agent's run itself is recorded in a file.
    def _settle(self, slot: ScheduleRun, error: str | None, now: datetime) -> None:
        try:
            with self._transaction(slot.owner) as conn:
                set_last_error(conn, slot.schedule_id, error=error, now=now)
                row = read_schedule(conn, slot.schedule_id)
        except Exception as exc:
            _log.warning("The outcome of %s is not stored: %s", slot, exc)
            return
        if error is None:
            self._told.discard((slot.owner, slot.schedule_id))
        elif row is not None:
            self._tell_owner(slot, row.name, error)

    # meiva:note
    # Wake the owner of a script that starts to fail: it did not start, ran past its time or
    # exited with an error. Later failures stay silent until a run succeeds, which clears the mark
    # in `runs.json`. A notice its owner's inbox did not take is sent again at the next failure.
    def _tell_owner(self, slot: ScheduleRun, name: str, error: str) -> None:
        owner = slot.owner
        if owner is None or (owner, slot.schedule_id) in self._told:
            return
        try:
            runs = self._agent_runs(owner)
            if runs.owner_told(slot.schedule_id):
                return
            key = f"{operation_key(owner, slot.schedule_id, slot.nominal)}:failed"
            self.sink.from_agent(owner, owner, key, _failure_notice(slot.schedule_id, name, error))
        except Exception as exc:
            _log.warning("The owner of %s was not told that it fails: %s", slot, exc)
            return
        self._told.add((owner, slot.schedule_id))
        try:
            runs.tell_owner(slot.schedule_id)
        except OSError as exc:
            _log.warning("The notice about %s is not recorded: %s", slot, exc)

    # meiva:note
    # A failed run's error carries the end of what the script printed (its traceback goes to
    # `latest.log`), bounded, so `meiva schedules get` and `runs` show the real cause and the
    # host log names it too, not only an exit status.
    def _failure(self, slot: ScheduleRun, verdict: str) -> str:
        try:
            tail = _log_tail(self.log_file(slot.owner, slot.schedule_id))
        except LookupError:
            tail = ""
        error = verdict if not tail else f"{verdict}: {tail}"
        _log.warning("Schedule %s of %s failed: %s", slot.schedule_id, slot.owner or "node", error)
        return error

    def running_slot(self, pid: int) -> ScheduleRun | None:
        with self._lock:
            for slot, run in self._runs.items():
                if run.process.pid == pid:
                    return slot
        return None

    def _is_running(self, scope: ScheduleScope, schedule_id: int) -> bool:
        return any((slot.owner, slot.schedule_id) == (scope, schedule_id) for slot in self._runs)

    def workspace(self, owner: UUID) -> Path:
        return self.launch.agent_workspace(owner)

    def log_file(self, scope: ScheduleScope, schedule_id: int) -> Path:
        return self._directory(scope, schedule_id) / LOG_FILE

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

    # meiva:note
    # Why a whole scope is not firing (its database is frozen for a transfer, not held by this
    # host, or unreadable), or None. Its rows cannot record `last_error` while the database is
    # not writable, so the front ends show this reason on each of them.
    def paused(self, scope: ScheduleScope) -> str | None:
        with self._lock:
            return self._paused.get(scope)

    # The schedules of one scope and the ids with a run still running.
    def snapshot(self, scope: ScheduleScope) -> tuple[tuple[ScheduleRow, ...], frozenset[int]]:
        with self._read(scope) as conn:
            rows = read_schedules(conn)
        running = frozenset(slot.schedule_id for slot in list(self._runs) if slot.owner == scope)
        return rows, running

    def runs(self, scope: ScheduleScope, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
        return self._records(scope).recent(schedule_id, limit=limit)

    def create(self, scope: ScheduleScope, new: NewSchedule) -> ScheduleRow:
        with self._lock, self._transaction(scope) as conn:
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
            if not delete_schedule(conn, schedule_id, host=scope is None):
                raise ScheduleNotFoundError(f"Unknown schedule_id: {schedule_id}")
            self._due[scope] = next_due(conn)

    # meiva:note
    # Fire once now, outside the schedule's own slots: the cursor does not move. The slot is the
    # current instant, so its operation key never collides with a scheduled one.
    def run_now(self, scope: ScheduleScope, schedule_id: int) -> ScheduleRow:
        with self._lock:
            row = self.read(scope, schedule_id)
            if self._is_running(scope, schedule_id):
                raise ValueError(f"schedule {schedule_id} is already running")
            now = self.now()
            self._deliver(scope, row, now, now)
            self.wake()
            return self.read(scope, schedule_id)
