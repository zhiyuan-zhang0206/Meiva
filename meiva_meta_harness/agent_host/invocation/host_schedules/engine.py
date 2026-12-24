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
from base.host.env.process_lifecycle import ProcessKind, spawn_plan
from base.host.env.processes import ProcessHomes, process_environment
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import ProcessControl
from meiva_meta_harness.domain.inbox.host_write import (
    MESSAGE_REFUSALS,
    OperationKeyConflictError,
)

from .builtins import BUILTIN_PREFIX
from .plan import (
    RETRY_WINDOW,
    FireDecision,
    FireFailure,
    RunState,
    RunVerdict,
    after_failure,
    decide_fire,
)
from .run_files import (
    clear_claim,
    read_told,
    schedule_directories,
    write_claim,
    write_told,
)
from .run_records import AgentRuns, MachineRuns, RunRecords
from .script_process import ScriptRun, ScriptStop
from .store import (
    RUNS_KEPT,
    NewSchedule,
    RunRow,
    ScheduleRow,
    advance_schedule,
    creator_uuid_of,
    delete_schedule,
    due_schedules,
    failed_one_shots,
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
# The process of a run recorded before its start: above any pid a system assigns.
_NO_PROCESS: Final[int] = 2**31 - 1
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
# How long a failed one-shot's owner is still looked for. A week outlasts a machine left off over
# a holiday weekend, and it ends the search for an owner that no longer exists.
_NOTICE_WINDOW: Final[timedelta] = timedelta(days=7)


# The script was started and then stopped because its process could not be recorded. It may have
# done part of its work, so its slot is over.
class ScriptAbandonedError(RuntimeError): ...


# After these a fire is not tried again. Any other failure, a local one too, may pass.
_FINAL: Final = (*MESSAGE_REFUSALS, ScriptAbandonedError)


# meiva:note
# Where a fire's message goes. An AgentSchedule sends as its owner, a NodeSchedule as
# `machine-schedule:<node>`; each raises when the target's inbox did not take it, with one
# of `MESSAGE_REFUSALS` when sending the same message again cannot help. Both are idempotent by `key`, so
# a fire that is tried again, or repeated after a crash, delivers once.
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


class RunsNotEndedError(RuntimeError):
    """A script run that was started here may still go on, so what asked for its end must wait."""


def _interrupted(reason: str) -> RunVerdict:
    return RunVerdict(kill=True, state=RunState.INTERRUPTED, error=reason)


def _going_on(slot: ScheduleRun, run: ScriptRun) -> str:
    return f"a run of schedule {slot.schedule_id} of {slot.owner or 'this node'}: {run.going_on}"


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


def _failure_notice(row: ScheduleRow, error: str) -> str:
    name = f"schedule {row.id} ({row.name})"
    if row.action == "message":
        what = f"Your {name} did not deliver its message to agent {row.target_agent_uuid}: {error}"
    else:
        log = f"{AGENT_WORK_DIRECTORY}/{row.id}/{LOG_FILE} in your workspace"
        what = f"The script of your {name} failed: {error}\n\nIts output is in {log}."
    if row.trigger.kind == "at":
        after = "It was due once and is now stopped. Start it again to repeat it at once."
    else:
        after = (
            "The schedule keeps its times. You are not told of further failures until it succeeds."
        )
    return f"{what}\n\n{after}"


# The slot a due schedule fires for. A one-shot keeps `run_at` while `next_fire_at` moves from
# try to try, so every try has the same operation key.
def _slot(row: ScheduleRow, due: datetime) -> datetime:
    return due if row.trigger.run_at is None else row.trigger.run_at


# meiva:note
# Whether a one-shot that is started still owes its first fire: it is being tried, or was stopped by
# hand before it was delivered, refused or given up. It keeps its slot and so its operation key,
# since the target may already have the message. Any other one is made due anew.
def _is_pending(row: ScheduleRow, now: datetime) -> bool:
    run_at = row.trigger.run_at
    if row.enabled or run_at is None:
        return True
    fired = row.last_fired_at is not None and row.last_fired_at >= run_at
    return not fired and row.last_error is None and now - run_at < RETRY_WINDOW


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
# again at once. A one-shot is over only once it fired: a failed fire is tried again within its
# window (`plan.after_failure`). A script run never outlives the host: `recover` (at start) and
# `stop` end every running run `interrupted`, and one that does not end holds its schedule back. A schedule that starts to fail wakes its owner once:
# the next notice comes only after a success.
@dataclass
class HostScheduleEngine:
    databases: ScheduleDatabases
    sink: MessageSink
    launch: ScriptLaunch
    now: Callable[[], datetime]
    timers: Timers
    process_control: ProcessControl
    register_process: RegisterProcess | None = None
    wake: Callable[[], None] = field(default=lambda: None, repr=False)
    _lock: _WorkerLock = field(default_factory=_WorkerLock, init=False, repr=False)
    _due: dict[ScheduleScope, datetime | None] = field(default_factory=dict, init=False)
    _hold: dict[ScheduleScope, datetime] = field(default_factory=dict, init=False)
    _paused: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _runs: dict[ScheduleRun, ScriptRun] = field(default_factory=dict, init=False)
    # Runs that ended while their record could not be written; each tick writes them again.
    _unrecorded: dict[ScheduleRun, RunRow] = field(default_factory=dict, init=False)
    # The outage a schedule's owner was told of, also while `owner-told.json` cannot be written.
    _told: dict[tuple[ScheduleScope, int], datetime] = field(default_factory=dict, init=False)
    # Why the runs an earlier host left in a scope are not looked through yet. Such a scope starts no
    # script: the earlier run of the same schedule may still be alive.
    _unrecovered: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _recovered: set[ScheduleScope] = field(default_factory=set[ScheduleScope], init=False)
    _rescan_at: datetime | None = field(default=None, init=False)

    # ---- lifecycle -------------------------------------------------------------------------

    def recover(self) -> None:
        """End what an earlier host left running, before anything else here starts a script. A scope
        that cannot be read now is left for the next rescan or its next script, whichever comes
        first, and holds up no other scope."""
        with self._lock:
            self._recovered.clear()
            self._recover_active()

    def _recover_active(self) -> None:
        for scope in (None, *self.databases.active_agents()):
            _ = self._recover(scope)

    # Look through the runs an earlier host left in a scope, once; or say why that was not possible.
    def _recover(self, scope: ScheduleScope) -> str | None:
        if scope in self._recovered:
            return None
        try:
            self._recover_scope(scope)
        except Exception as exc:
            reason = self._unrecovered[scope] = f"{type(exc).__name__}: {exc}"
            _log.warning("Script runs of %s are not recovered: %s", scope or "this node", exc)
            return reason
        self._recovered.add(scope)
        _ = self._unrecovered.pop(scope, None)
        return None

    # Asked for every scope by itself: an Agent may have become active, or leave, without ever having
    # been among the active ones when this host started.
    def _require_recovered(self, scope: ScheduleScope) -> None:
        if (reason := self._recover(scope)) is not None:
            raise RunsNotEndedError(
                f"the script runs of an earlier host are not ended yet: {reason}"
            )

    # meiva:note
    # What may go on is kept like a run of this host that does not end. The claims go first: they are
    # enough to stop a process also when the records cannot be read.
    def _recover_scope(self, scope: ScheduleScope) -> None:
        try:
            records = self._records(scope)
        except LookupError:
            # An Agent without a workspace here, such as a cloud session, never ran a script here.
            return
        going_on: dict[int, tuple[Path, str]] = {}
        for schedule_id, directory in schedule_directories(records.root).items():
            if self._is_running(scope, schedule_id):
                continue
            why = self._stop_process(directory, None, wait=True)
            if why is None:
                clear_claim(directory)
            else:
                going_on[schedule_id] = directory, why
        left = [
            run
            for run in records.running()
            if not self._is_running(scope, run.schedule_id)
            # Its end is known and only waits to be written.
            and ScheduleRun(scope, run.schedule_id, run.nominal_fire_at) not in self._unrecorded
        ]
        for schedule_id, (directory, why) in going_on.items():
            now = self.now()
            unknown = RunRow(schedule_id, now, RunState.RUNNING, _NO_PROCESS, now, None, None)
            record = next((run for run in left if run.schedule_id == schedule_id), unknown)
            slot = ScheduleRun(scope, schedule_id, record.nominal_fire_at)
            verdict = _interrupted("host restarted")
            self._keep(slot, ScriptRun(record, directory, None, now, verdict), why)
        for run in left:
            if ScheduleRun(scope, run.schedule_id, run.nominal_fire_at) in self._runs:
                continue
            if not self._end_interrupted(scope, run, "host restarted"):
                raise OSError(f"the end of a run of schedule {run.schedule_id} cannot be recorded")

    def stop(self) -> None:
        with self._lock:
            self._observe_runs(self.now(), leaving=True)
            _ = self._interrupt(list(self._runs), "host stopped")

    # meiva:note
    # Stop running an agent's schedules here, before it is frozen to move to another host. The
    # schedules and their directories move with it and go on there. A run that may still go on here
    # refuses the move: the other host would start a second one beside it.
    def release(self, agent: UUID) -> None:
        with self._lock:
            self._require_recovered(agent)
            self._observe_runs(self.now(), leaving=True, only=agent)
            alive = self._interrupt(
                [slot for slot in self._runs if slot.owner == agent], "agent moved"
            )
            if alive:
                raise RunsNotEndedError(
                    "the Agent stays on this Host, or its script would run on both: "
                    + "; ".join(self._not_ending(slot) for slot in alive)
                    + ". Move it again once the process has ended; a restart of this machine ends it"
                )
            _ = self._due.pop(agent, None)
            self._recovered.discard(agent)
            # Its directory says what it was told; it may succeed elsewhere and come back.
            self._told = {key: out for key, out in self._told.items() if key[0] != agent}
            for slot in [slot for slot in self._unrecorded if slot.owner == agent]:
                del self._unrecorded[slot]

    # A run never outlives the host: it ends `interrupted` whatever it was doing, so there is no
    # grace period to wait out. Returns the runs that may go on; they keep claim and record.
    def _interrupt(self, slots: Iterable[ScheduleRun], reason: str) -> list[ScheduleRun]:
        alive: list[ScheduleRun] = []
        for slot in slots:
            run = self._runs[slot]
            # One with a verdict was stopped already, and once more just now.
            if run.verdict is None:
                why = self._stop_process(run.directory, run.child, wait=True)
                if why is None:
                    del self._runs[slot]
                    _ = self._end_interrupted(slot.owner, run.record, reason)
                    continue
                self._keep(slot, replace(run, verdict=_interrupted(reason)), why)
            alive.append(slot)
        return alive

    @property
    def _stop_process(self) -> ScriptStop:
        return ScriptStop(self.launch.node, self.timers, self.process_control)

    def _keep(self, slot: ScheduleRun, run: ScriptRun, why: str) -> None:
        self._runs[slot] = replace(run, going_on=why)
        _log.warning("%s; it is stopped again until it ends", self._not_ending(slot))

    def _not_ending(self, slot: ScheduleRun) -> str:
        return _going_on(slot, self._runs[slot])

    # meiva:note
    # A recurring schedule runs again at its next slot. A one-shot does not, so it ends as a failure
    # and the next rescan, here or where its agent moved, tells its owner. The failure is stored
    # first: a run that is still recorded as running is ended again at the next start. Returns whether
    # the end is recorded.
    def _end_interrupted(self, scope: ScheduleScope, run: RunRow, reason: str) -> bool:
        try:
            with self._transaction(scope) as conn:
                row = read_schedule(conn, run.schedule_id)
                if row is not None and row.trigger.run_at == run.nominal_fire_at:
                    error = f"interrupted, it may have done part of its work: {reason}"
                    set_last_error(conn, row.id, error=error, now=self.now())
        except Exception as exc:
            _log.warning("The interrupted run of schedule %s stays: %s", run.schedule_id, exc)
            return False
        return self._finish(scope, self._ended(run, RunState.INTERRUPTED, reason))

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

    def trouble(self) -> str | None:
        """What holds schedules back now, one reason for each scope; the others go on."""
        with self._lock:
            held = {**self._paused, **self._unrecovered}
            alive = [self._not_ending(slot) for slot, run in self._runs.items() if run.verdict]
        reasons = [f"{scope or 'this node'}: {why}" for scope, why in held.items()]
        return "; ".join((*reasons, *alive)) or None

    def reload(self) -> None:
        """Read every schedule again now: rows changed that this engine did not write."""
        with self._lock:
            self._rescan_at = None
        self.wake()

    def _rescan(self, now: datetime) -> None:
        self._recover_active()
        self._hold.clear()
        self._paused.clear()
        due: dict[ScheduleScope, datetime | None] = {}
        with self.databases.host_transaction(write=False) as conn:
            due[None] = next_due(conn)
            failed = [(None, row) for row in failed_one_shots(conn, now - _NOTICE_WINDOW)]
        for agent in self.databases.active_agents():
            try:
                with self.databases.agent_transaction(agent, write=False) as conn:
                    head = next_due(conn)
                    ended = failed_one_shots(conn, now - _NOTICE_WINDOW)
            except Exception as exc:
                _log.warning("Schedules of agent %s are unreadable: %s", agent, exc)
                self._paused[agent] = f"{type(exc).__name__}: {exc}"
                continue
            failed += [(agent, row) for row in ended]
            if head is not None:
                due[agent] = head
        self._due = due
        # Only now: a rescan that failed is due again at the next tick.
        self._rescan_at = now + RESCAN
        # A one-shot has no later failure at which a notice that was not taken is sent again.
        for scope, row in failed:
            if row.trigger.run_at is not None and row.last_error is not None:
                self._tell_owner(
                    ScheduleRun(scope, row.id, row.trigger.run_at), row, row.last_error
                )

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
        if row.next_fire_at is None:
            return
        slot = ScheduleRun(scope, row.id, _slot(row, row.next_fire_at))
        running = self._is_running(scope, row.id)
        decision = decide_fire(next_fire_at=row.next_fire_at, running=running, now=now)
        if decision is FireDecision.NOT_DUE:
            return
        failure = self._attempt(slot, row, decision, now)
        upcoming, error = advance(row.trigger, nominal=slot.nominal, now=now), None
        tell_owner = False
        if failure is not None:
            error = failure.error
            after = after_failure(failure, run_at=row.trigger.run_at, next_slot=upcoming, now=now)
            upcoming = after.next_fire_at
            if after.retry and upcoming is not None:
                error = f"{error} (tried again at {format_instant(upcoming)})"
            _log.warning("Schedule %s of %s did not fire: %s", row.id, scope or "node", error)
            tell_owner = after.tell_owner
        with self._transaction(scope) as conn:
            advance_schedule(
                conn,
                row.id,
                next_fire_at=upcoming,
                fired_at=now if error is None else None,
                error=error,
                now=now,
            )
        if tell_owner and error is not None:
            self._tell_owner(slot, row, error)

    def _attempt(
        self, slot: ScheduleRun, row: ScheduleRow, decision: FireDecision, now: datetime
    ) -> FireFailure | None:
        if row.action == "script":
            try:
                known = self._earlier_run(slot)
            except RunsNotEndedError as exc:
                return FireFailure(str(exc), held=True)
            if isinstance(known, RunRow):
                return self._after_recorded(slot, known)
            if known is not None:
                return FireFailure(known, skipped=True, held=True)
        try:
            if decision is FireDecision.SKIP_OVERRUN:
                return FireFailure("overrun: the previous run was still running", skipped=True)
            self._deliver(slot.owner, row, slot.nominal, now)
        except Exception as exc:
            return FireFailure(f"{type(exc).__name__}: {exc}", final=isinstance(exc, _FINAL))
        return None

    # What keeps a script from starting in this slot: the slot's own run, or why an earlier run of
    # the schedule may go on. Only a scope that was looked through can tell. One whose records cannot
    # be read has to be looked through again.
    def _earlier_run(self, slot: ScheduleRun) -> RunRow | str | None:
        self._require_recovered(slot.owner)
        try:
            runs = self._records(slot.owner).recent(slot.schedule_id, limit=RUNS_KEPT)
        except LookupError:
            # An Agent without a workspace here: the start says so.
            return None
        except OSError:
            self._recovered.discard(slot.owner)
            self._require_recovered(slot.owner)
            raise RunsNotEndedError("the script runs could not be read just now") from None
        for run in runs:
            if run.nominal_fire_at == slot.nominal:
                return run
        for other, run in self._runs.items():
            if other[:2] == slot[:2] and run.verdict is not None:
                return _going_on(other, run)
        return None

    # meiva:note
    # A run is recorded before its process starts, so a slot with a record may have run and never
    # runs again. Its record says how the slot ended when the cursor was not stored. One still
    # recorded as running that this host does not run was left half started.
    def _after_recorded(self, slot: ScheduleRun, run: RunRow) -> FireFailure | None:
        if run.state is RunState.SUCCEEDED or slot in self._runs:
            return None
        if run.state is RunState.FAILED:
            return FireFailure(run.error or "failed", final=True)
        if run.state is RunState.RUNNING:
            ended = self._ended(run, RunState.INTERRUPTED, "interrupted at its start")
            _ = self._finish(slot.owner, ended)
        error = "interrupted before its start was confirmed; it may have run"
        return FireFailure(error, final=True, skipped=True)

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

    def _start_script(self, slot: ScheduleRun, row: ScheduleRow, now: datetime) -> None:
        if any(end[:2] == slot[:2] for end in self._unrecorded):
            raise OSError("the end of the previous run cannot be recorded")
        text = self._script_text(row)
        workdir = self._directory(slot.owner, row.id)
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = (workdir / SCRIPT_FILE).write_text(text, encoding="utf-8")
        # An agent's script may import modules it keeps beside it.
        isolated = ("-I",) if slot.owner is None else ()
        environment = self._environment(slot, row)
        records = self._records(slot.owner)
        record = RunRow(row.id, slot.nominal, RunState.RUNNING, _NO_PROCESS, now, None, None)
        with (workdir / LOG_FILE).open("wb") as log:
            records.start(record)
            try:
                child = subprocess.Popen(  # noqa: S603 - the interpreter and a fixed file name
                    [str(self.launch.interpreter), *isolated, "-B", SCRIPT_FILE],
                    cwd=workdir,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=spawn_plan(ProcessKind.SCHEDULE).start_new_session,
                )
            except Exception:
                records.withdraw(record)
                raise
        record = replace(record, pgid=child.pid)
        run = ScriptRun(record, workdir, child, now + timedelta(seconds=row.timeout_seconds))
        try:
            # A process that is already gone needs no claim.
            with suppress(psutil.NoSuchProcess):
                birth = OwnedProcess.capture(psutil.Process(child.pid))
                write_claim(workdir, self.launch.node, birth)
            records.launched(record)
            if self.register_process is not None:
                self.register_process(child.pid, slot)
        except Exception as exc:
            error = f"stopped after its start, it may have run: {type(exc).__name__}: {exc}"
            why = self._stop_process(workdir, child, wait=True)
            if why is None:
                _ = self._finish(slot.owner, self._ended(record, RunState.FAILED, error))
            else:
                verdict = RunVerdict(kill=True, state=RunState.FAILED, error=error)
                self._keep(slot, replace(run, verdict=verdict), why)
            raise ScriptAbandonedError(error) from exc
        except BaseException:
            _ = self._stop_process(workdir, child, wait=True)
            raise
        self._runs[slot] = run

    def _ended(self, run: RunRow, state: RunState, error: str | None) -> RunRow:
        return replace(run, state=state, error=error, finished_at=self.now())

    # Whether the end of the run is recorded.
    def _finish(self, scope: ScheduleScope, ended: RunRow) -> bool:
        try:
            records = self._records(scope)
            records.finish(ended)
            clear_claim(records.root / str(ended.schedule_id))
        except (LookupError, OSError, SQLiteError) as exc:
            _log.warning("The end of a run of %s is not recorded: %s", ended.schedule_id, exc)
            return False
        return True

    # meiva:note
    # Settle the runs that ended. `leaving`: the host stops or the agent moves away. A notice
    # is then left to the next start or failure, since sending one can wait on another machine. `only`
    # is the agent that leaves: the runs of the others are left to the next tick, which tells.
    def _observe_runs(
        self, now: datetime, *, leaving: bool = False, only: UUID | None = None
    ) -> None:
        self._record_ends(now)
        for slot, run in list(self._runs.items()):
            if only is not None and slot.owner != only:
                continue
            stopped_before = run.verdict is not None
            verdict = run.verdict or run.look(now)
            if verdict is None:
                continue
            # The leader is gone or past its deadline: nothing of the run outlives it.
            wait = leaving or not stopped_before
            why = self._stop_process(run.directory, run.child, wait=wait)
            if why is None:
                self._close(slot, run.record, verdict, now, tell=not leaving)
            elif why != run.going_on:
                self._keep(slot, replace(run, verdict=verdict), why)

    # Nothing of the run is left: record how it ended.
    def _close(
        self, slot: ScheduleRun, record: RunRow, verdict: RunVerdict, now: datetime, *, tell: bool
    ) -> None:
        if verdict.state is RunState.INTERRUPTED:
            # Until its end is recorded it stays, and is looked at again.
            if self._end_interrupted(slot.owner, record, verdict.error or "interrupted"):
                del self._runs[slot]
            return
        del self._runs[slot]
        failed = verdict.state is RunState.FAILED
        error = self._failure(slot, verdict.error or "failed") if failed else verdict.error
        ended = self._ended(record, verdict.state, error)
        recorded = self._finish(slot.owner, ended)
        if not recorded:
            self._unrecorded[slot] = ended
        if recorded or failed:
            self._settle(slot, error, now, tell=tell)

    # meiva:note
    # Write the ends that could not be recorded. A success counts for the schedule only once it is
    # recorded, because it names the next outage.
    def _record_ends(self, now: datetime) -> None:
        for slot, ended in list(self._unrecorded.items()):
            if self._finish(slot.owner, ended):
                del self._unrecorded[slot]
                if ended.state is RunState.SUCCEEDED:
                    self._settle(slot, None, now, tell=False)

    # meiva:note
    # Every settled run writes its schedule's row, a success too: the write is what the listings of
    # an `agent.db` notice, since an agent's run itself is recorded in a file.
    def _settle(self, slot: ScheduleRun, error: str | None, now: datetime, *, tell: bool) -> None:
        try:
            with self._transaction(slot.owner) as conn:
                set_last_error(conn, slot.schedule_id, error=error, now=now)
                row = read_schedule(conn, slot.schedule_id)
        except Exception as exc:
            _log.warning("The outcome of %s is not stored: %s", slot, exc)
            return
        if tell and error is not None and row is not None:
            self._tell_owner(slot, row, error)

    # meiva:note
    # Wake the owner of a schedule that starts to fail: its message was not delivered, or its script
    # did not start, ran past its time or exited with an error. A schedule of the machine belongs to
    # the `/mcp` caller that created it; one the release or a user created has no one to wake. An
    # outage has one notice under one key. Until the owner's inbox takes it, it is sent again: a
    # recurring schedule's at its next failure, a one-shot's at each rescan.
    def _tell_owner(self, slot: ScheduleRun, row: ScheduleRow, error: str) -> None:
        scope, creator = slot.owner, creator_uuid_of(row)
        if scope is None and creator is None:
            return
        try:
            directory = self._directory(scope, row.id)
            outage = self._outage(scope, row)
            if outage in (self._told.get((scope, row.id)), read_told(directory)):
                return
            key = f"{operation_key(scope, row.id, outage)}:failed"
            # A conflict means that the owner has this outage's notice, with an earlier error.
            with suppress(OperationKeyConflictError):
                if scope is not None:
                    self.sink.from_agent(scope, scope, key, _failure_notice(row, error))
                elif creator is not None:
                    self.sink.from_node(UUID(creator), key, _failure_notice(row, error))
        except Exception as exc:
            _log.warning("The owner of %s was not told that it fails: %s", slot, exc)
            return
        self._told[scope, row.id] = outage
        try:
            write_told(directory, outage)
        except OSError as exc:
            _log.warning("The notice about %s is not recorded: %s", slot, exc)

    # meiva:note
    # The name of the outage a failing schedule is in: the instant of a one-shot, else the last
    # success or, before any, the creation. It is read from what is stored anyway, so it is the
    # same after a restart and when nothing can be written in the schedule's directory.
    def _outage(self, scope: ScheduleScope, row: ScheduleRow) -> datetime:
        if row.trigger.run_at is not None:
            return row.trigger.run_at
        if row.action == "message":
            return row.last_fired_at or row.created_at
        unrecorded = [run for slot, run in self._unrecorded.items() if slot[:2] == (scope, row.id)]
        runs = (*unrecorded, *self._records(scope).recent(row.id, limit=RUNS_KEPT))
        successes = (run.nominal_fire_at for run in runs if run.state is RunState.SUCCEEDED)
        return next(successes, row.created_at)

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
                if run.verdict is None and run.record.pgid == pid:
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
            run_at = None
            if upcoming is not None and upcoming < now:
                upcoming = now
                run_at = None if _is_pending(row, now) else now
            set_schedule_enabled(
                conn,
                schedule_id,
                next_fire_at=upcoming,
                now=now,
                run_at=run_at,
                # Its owner or the user ended the tries: it did not end in a failure.
                clear_error=not enabled and row.enabled and row.trigger.kind == "at",
            )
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
            # First: it may find that a run of an earlier host goes on.
            if row.action == "script":
                self._require_recovered(scope)
            if self._is_running(scope, schedule_id):
                raise ValueError(f"schedule {schedule_id} is already running")
            now = self.now()
            self._deliver(scope, row, now, now)
            self.wake()
            return self.read(scope, schedule_id)
