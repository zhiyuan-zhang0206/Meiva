# meiva:note
# Active script-run execution, recovery, stopping, closing, structured outcome settlement,
# and per-scope run records for `HostScheduleEngine`. Keeps schedule-index decisions and
# front-end writes in `engine.py`; callers hold `HostScheduleEngine._lock`.

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Final
from uuid import UUID

from base.api_contracts.host.schedule_capability import ScheduleRunResult
from base.clock import Timers
from base.native_process.process_control import ProcessControl
from meiva_meta_harness.domain.inbox.host_write import OperationKeyConflictError

from .builtins import BUILTIN_PREFIX
from .failure_notices import format_failure, settle_failure
from .plan import FireFailure, RunState, RunVerdict
from .run_files import (
    allocate_result_path,
    clear_claim,
    clear_stale_results,
    consume_result_file,
    remove_result_file,
    schedule_directories,
)
from .run_records import AgentRuns, HostDatabase, MachineRuns, RunRecords
from .script_process import (
    RegisterProcess,
    RunsNotEndedError,
    ScheduleRun,
    ScriptAbandonedError,
    ScriptLaunch,
    ScriptRun,
    ScriptStop,
    build_script_environment,
    going_on_reason,
    interrupted_verdict,
    operation_key,
    record_script_claim,
    spawn_script_child,
)
from .script_result import decide_script_outcome, resolve_wake_target
from .store import (
    RUNS_KEPT,
    RunRow,
    ScheduleRow,
    creator_uuid_of,
    delete_schedule,
    next_due,
    read_schedule,
    set_last_error,
    set_schedule_enabled,
)

_log = logging.getLogger(__name__)

SCRIPT_FILE: Final[str] = "run.py"
LOG_FILE: Final[str] = "latest.log"
# The process of a run recorded before its start: above any pid a system assigns.
_NO_PROCESS: Final[int] = 2**31 - 1
# Where an agent's scripts run, under its workspace.
AGENT_WORK_DIRECTORY: Final[str] = "schedules"


@dataclass(frozen=True, slots=True)
class ScriptRunHost:
    """Live host state and callbacks passed by `HostScheduleEngine` per locked call."""

    databases: HostDatabase
    active_agents: Callable[[], Iterable[UUID]]
    transaction: Callable[[UUID | None], AbstractContextManager[Connection]]
    read_schedule: Callable[[UUID | None, int], ScheduleRow]
    send_agent: Callable[[UUID, UUID, str, str], None]
    send_node: Callable[[UUID, str, str], None]
    launch: ScriptLaunch
    now: Callable[[], datetime]
    timers: Timers
    process_control: ProcessControl
    register_process: RegisterProcess | None
    wake: Callable[[], None]
    due: dict[UUID | None, datetime | None]
    told: dict[tuple[UUID | None, int], datetime]


def records_for(launch: ScriptLaunch, databases: HostDatabase, scope: UUID | None) -> RunRecords:
    if scope is None:
        return MachineRuns(launch.work_root, databases)
    return agent_runs_for(launch, scope)


def agent_runs_for(launch: ScriptLaunch, owner: UUID) -> AgentRuns:
    return AgentRuns(launch.agent_workspace(owner) / AGENT_WORK_DIRECTORY)


def directory_for(
    launch: ScriptLaunch, databases: HostDatabase, scope: UUID | None, schedule_id: int
) -> Path:
    return records_for(launch, databases, scope).root / str(schedule_id)


def log_file_for(
    launch: ScriptLaunch, databases: HostDatabase, scope: UUID | None, schedule_id: int
) -> Path:
    return directory_for(launch, databases, scope, schedule_id) / LOG_FILE


def reset_agent_breaker(launch: ScriptLaunch, scope: UUID | None, row: ScheduleRow) -> None:
    if scope is None or row.enabled or row.action != "script":
        return
    try:
        agent_runs_for(launch, scope).reset_breaker(row.id)
    except (LookupError, OSError) as exc:
        _log.warning("Could not reset circuit breaker for (%s, %s): %s", scope, row.id, exc)


def _script_text(launch: ScriptLaunch, row: ScheduleRow) -> str:
    if row.script_text is not None:
        return row.script_text
    ref = row.script_ref
    if ref is None or not ref.startswith(BUILTIN_PREFIX):
        raise ValueError(f"unsupported script reference: {ref!r}")
    script = launch.builtins().get(ref.removeprefix(BUILTIN_PREFIX))
    if script is None:
        raise ValueError(f"built-in {ref!r} is not in the running release")
    return script.read_text(encoding="utf-8")


@dataclass(slots=True)
class ScriptRuns:
    """Tracks live script runs, unrecorded endings, and recovery state across scopes."""

    runs: dict[ScheduleRun, ScriptRun] = field(default_factory=dict)
    # Runs that ended while their record could not be written; each tick writes them again.
    unrecorded: dict[ScheduleRun, RunRow] = field(default_factory=dict)
    # Why the runs an earlier host left in a scope are not looked through yet. Such a scope starts
    # no script: the earlier run of the same schedule may still be alive.
    unrecovered: dict[UUID | None, str] = field(default_factory=dict)
    recovered: set[UUID | None] = field(default_factory=set[UUID | None])

    def is_running(self, scope: UUID | None, schedule_id: int) -> bool:
        return any((slot.owner, slot.schedule_id) == (scope, schedule_id) for slot in self.runs)

    def running_ids(self, scope: UUID | None) -> frozenset[int]:
        return frozenset(slot.schedule_id for slot in list(self.runs) if slot.owner == scope)

    def running_slot(self, pid: int) -> ScheduleRun | None:
        for slot, run in self.runs.items():
            if run.verdict is None and run.record.pgid == pid:
                return slot
        return None

    def alive_reasons(self) -> list[str]:
        return [self._not_ending(slot) for slot, run in self.runs.items() if run.verdict]

    # ---- lifecycle & recovery --------------------------------------------------------------

    def recover(self, host: ScriptRunHost) -> None:
        """End what an earlier host left running, before anything else here starts a script."""
        self.recovered.clear()
        self.recover_active(host)
        active = {run.result_path for run in self.runs.values() if run.result_path is not None}
        clear_stale_results(host.launch.work_root, active)

    def recover_active(self, host: ScriptRunHost) -> None:
        for scope in (None, *host.active_agents()):
            _ = self._recover(host, scope)

    # Look through the runs an earlier host left in a scope, once; or say why that was not possible.
    def _recover(self, host: ScriptRunHost, scope: UUID | None) -> str | None:
        if scope in self.recovered:
            return None
        try:
            self._recover_scope(host, scope)
        except Exception as exc:
            reason = self.unrecovered[scope] = f"{type(exc).__name__}: {exc}"
            _log.warning("Script runs of %s are not recovered: %s", scope or "this node", exc)
            return reason
        self.recovered.add(scope)
        _ = self.unrecovered.pop(scope, None)
        return None

    # Asked for every scope by itself: an Agent may have become active, or leave, without ever
    # having been among the active ones when this host started.
    def require_recovered(self, host: ScriptRunHost, scope: UUID | None) -> None:
        if (reason := self._recover(host, scope)) is not None:
            raise RunsNotEndedError(
                f"the script runs of an earlier host are not ended yet: {reason}"
            )

    # meiva:note
    # What may go on is kept like a run of this host that does not end. The claims go first: they
    # are enough to stop a process also when the records cannot be read.
    def _recover_scope(self, host: ScriptRunHost, scope: UUID | None) -> None:
        try:
            records = records_for(host.launch, host.databases, scope)
        except LookupError:
            # An Agent without a workspace here, such as a cloud session, never ran a script here.
            return
        going_on: dict[int, tuple[Path, str]] = {}
        for schedule_id, directory in schedule_directories(records.root).items():
            if self.is_running(scope, schedule_id):
                continue
            why = self._stop_process(host, directory, None, wait=True)
            if why is None:
                clear_claim(directory)
            else:
                going_on[schedule_id] = directory, why
        left = [
            run
            for run in records.running()
            if not self.is_running(scope, run.schedule_id)
            # Its end is known and only waits to be written.
            and ScheduleRun(scope, run.schedule_id, run.nominal_fire_at) not in self.unrecorded
        ]
        for schedule_id, (directory, why) in going_on.items():
            now = host.now()
            unknown = RunRow(schedule_id, now, RunState.RUNNING, _NO_PROCESS, now, None, None)
            record = next((run for run in left if run.schedule_id == schedule_id), unknown)
            slot = ScheduleRun(scope, schedule_id, record.nominal_fire_at)
            verdict = interrupted_verdict("host restarted")
            self._keep(slot, ScriptRun(record, directory, None, now, verdict), why)
        for run in left:
            if ScheduleRun(scope, run.schedule_id, run.nominal_fire_at) in self.runs:
                continue
            if not self._end_interrupted(host, scope, run, "host restarted"):
                raise OSError(f"the end of a run of schedule {run.schedule_id} cannot be recorded")

    def stop(self, host: ScriptRunHost) -> None:
        self.observe(host, host.now(), leaving=True)
        _ = self._interrupt(host, list(self.runs), "host stopped")

    # meiva:note
    # Stop running an agent's schedules here, before it is frozen to move to another host. The
    # schedules and their directories move with it and go on there. A run that may still go on here
    # refuses the move: the other host would start a second one beside it.
    def release(self, host: ScriptRunHost, agent: UUID) -> None:
        self.require_recovered(host, agent)
        self.observe(host, host.now(), leaving=True, only=agent)
        alive = self._interrupt(
            host, [slot for slot in self.runs if slot.owner == agent], "agent moved"
        )
        if alive:
            raise RunsNotEndedError(
                "the Agent stays on this Host, or its script would run on both: "
                + "; ".join(self._not_ending(slot) for slot in alive)
                + ". Move it again once the process has ended; a restart of this machine ends it"
            )
        self.recovered.discard(agent)
        for slot in [slot for slot in self.unrecorded if slot.owner == agent]:
            del self.unrecorded[slot]

    # A run never outlives the host: it ends `interrupted` whatever it was doing, so there is no
    # grace period to wait out. Returns the runs that may go on; they keep claim and record.
    def _interrupt(
        self, host: ScriptRunHost, slots: Iterable[ScheduleRun], reason: str
    ) -> list[ScheduleRun]:
        alive: list[ScheduleRun] = []
        for slot in slots:
            run = self.runs[slot]
            # One with a verdict was stopped already, and once more just now.
            if run.verdict is None:
                why = self._stop_process(host, run.directory, run.child, wait=True)
                if why is None:
                    del self.runs[slot]
                    remove_result_file(run.result_path)
                    _ = self._end_interrupted(host, slot.owner, run.record, reason)
                    continue
                self._keep(slot, replace(run, verdict=interrupted_verdict(reason)), why)
            alive.append(slot)
        return alive

    def _stop_process(
        self,
        host: ScriptRunHost,
        directory: Path,
        child: subprocess.Popen[bytes] | None,
        *,
        wait: bool,
    ) -> str | None:
        return ScriptStop(host.launch.node, host.timers, host.process_control)(
            directory, child, wait=wait
        )

    def _keep(self, slot: ScheduleRun, run: ScriptRun, why: str) -> None:
        self.runs[slot] = replace(run, going_on=why)
        _log.warning("%s; it is stopped again until it ends", self._not_ending(slot))

    def _not_ending(self, slot: ScheduleRun) -> str:
        return going_on_reason(slot, self.runs[slot])

    # meiva:note
    # A recurring schedule runs again at its next slot. A one-shot does not, so it ends as a failure
    # and the next rescan, here or where its agent moved, tells its owner. The failure is stored
    # first: a run that is still recorded as running is ended again at the next start. Returns
    # whether the end is recorded.
    def _end_interrupted(
        self, host: ScriptRunHost, scope: UUID | None, run: RunRow, reason: str
    ) -> bool:
        try:
            with host.transaction(scope) as conn:
                row = read_schedule(conn, run.schedule_id)
                if row is not None and row.trigger.run_at == run.nominal_fire_at:
                    error = f"interrupted, it may have done part of its work: {reason}"
                    set_last_error(conn, row.id, error=error, now=host.now())
        except Exception as exc:
            _log.warning("The interrupted run of schedule %s stays: %s", run.schedule_id, exc)
            return False
        return self._finish(host, scope, self._ended(host, run, RunState.INTERRUPTED, reason))

    # ---- pre-fire checks & launch ----------------------------------------------------------

    # What keeps a script from starting in this slot: the slot's own run, or why an earlier run of
    # the schedule may go on. Only a scope that was looked through can tell. One whose records
    # cannot be read has to be looked through again.
    def earlier_run(self, host: ScriptRunHost, slot: ScheduleRun) -> RunRow | str | None:
        self.require_recovered(host, slot.owner)
        try:
            runs = records_for(host.launch, host.databases, slot.owner).recent(
                slot.schedule_id, limit=RUNS_KEPT
            )
        except LookupError:
            # An Agent without a workspace here: the start says so.
            return None
        except OSError:
            self.recovered.discard(slot.owner)
            self.require_recovered(host, slot.owner)
            raise RunsNotEndedError("the script runs could not be read just now") from None
        for run in runs:
            if run.nominal_fire_at == slot.nominal:
                return run
        for other, run in self.runs.items():
            if other[:2] == slot[:2] and run.verdict is not None:
                return going_on_reason(other, run)
        return None

    # meiva:note
    # A run is recorded before its process starts, so a slot with a record may have run and never
    # runs again. Its record says how the slot ended when the cursor was not stored. One still
    # recorded as running that this host does not run was left half started.
    def after_recorded(
        self, host: ScriptRunHost, slot: ScheduleRun, run: RunRow
    ) -> FireFailure | None:
        if run.state is RunState.SUCCEEDED or slot in self.runs:
            return None
        if run.state is RunState.FAILED:
            return FireFailure(run.error or "failed", final=True)
        if run.state is RunState.RUNNING:
            ended = self._ended(host, run, RunState.INTERRUPTED, "interrupted at its start")
            _ = self._finish(host, slot.owner, ended)
        error = "interrupted before its start was confirmed; it may have run"
        return FireFailure(error, final=True, skipped=True)

    def start(
        self, host: ScriptRunHost, slot: ScheduleRun, row: ScheduleRow, now: datetime
    ) -> None:
        if any(end[:2] == slot[:2] for end in self.unrecorded):
            raise OSError("the end of the previous run cannot be recorded")
        # First: a time that cannot be computed must not leave a script that nothing ends.
        deadline = now + timedelta(seconds=row.timeout_seconds)
        text = _script_text(host.launch, row)
        workdir = directory_for(host.launch, host.databases, slot.owner, row.id)
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = (workdir / SCRIPT_FILE).write_text(text, encoding="utf-8")
        result_path = allocate_result_path(
            host.launch.work_root, operation_key(slot.owner, slot.schedule_id, slot.nominal)
        )
        environment = build_script_environment(
            owner=slot.owner,
            nominal=slot.nominal,
            row=row,
            result_path=result_path,
            node=host.launch.node,
            sdk_socket=host.launch.sdk_socket,
            environ=host.launch.environ,
            homes=host.launch.homes,
        )
        records = records_for(host.launch, host.databases, slot.owner)
        record = RunRow(row.id, slot.nominal, RunState.RUNNING, _NO_PROCESS, now, None, None)
        with (workdir / LOG_FILE).open("wb") as log:
            records.start(record)
            try:
                child = spawn_script_child(
                    interpreter=host.launch.interpreter,
                    # An agent's script may import modules it keeps beside it.
                    isolated=slot.owner is None,
                    script_file=SCRIPT_FILE,
                    workdir=workdir,
                    environment=environment,
                    log=log,
                )
            except Exception:
                remove_result_file(result_path)
                records.withdraw(record)
                raise
        record = replace(record, pgid=child.pid)
        run = ScriptRun(record, workdir, child, deadline, result_path=result_path)
        try:
            record_script_claim(workdir, host.launch.node, child.pid)
            records.launched(record)
            if host.register_process is not None:
                host.register_process(child.pid, slot)
        except Exception as exc:
            error = f"stopped after its start, it may have run: {type(exc).__name__}: {exc}"
            why = self._stop_process(host, workdir, child, wait=True)
            if why is None:
                remove_result_file(result_path)
                _ = self._finish(
                    host, slot.owner, self._ended(host, record, RunState.FAILED, error)
                )
            else:
                verdict = RunVerdict(kill=True, state=RunState.FAILED, error=error)
                self._keep(slot, replace(run, verdict=verdict), why)
            raise ScriptAbandonedError(error) from exc
        except BaseException:
            if self._stop_process(host, workdir, child, wait=True) is None:
                remove_result_file(result_path)
            raise
        self.runs[slot] = run

    # ---- observation & closing -------------------------------------------------------------

    def _ended(
        self, host: ScriptRunHost, run: RunRow, state: RunState, error: str | None
    ) -> RunRow:
        return replace(run, state=state, error=error, finished_at=host.now())

    # Whether the end of the run is recorded.
    def _finish(self, host: ScriptRunHost, scope: UUID | None, ended: RunRow) -> bool:
        try:
            records = records_for(host.launch, host.databases, scope)
            records.finish(ended)
            clear_claim(records.root / str(ended.schedule_id))
        except (LookupError, OSError, SQLiteError) as exc:
            _log.warning("The end of a run of %s is not recorded: %s", ended.schedule_id, exc)
            return False
        return True

    # meiva:note
    # Settle the runs that ended. `leaving`: the host stops or the agent moves away. A notice
    # is then left to the next start or failure, since sending one can wait on another machine.
    # `only` is the agent that leaves: the runs of the others are left to the next tick, which
    # tells.
    def observe(
        self,
        host: ScriptRunHost,
        now: datetime,
        *,
        leaving: bool = False,
        only: UUID | None = None,
    ) -> None:
        self._record_ends(host, now)
        for slot, run in list(self.runs.items()):
            if only is not None and slot.owner != only:
                continue
            stopped_before = run.verdict is not None
            verdict = run.verdict or run.look(now)
            if verdict is None:
                continue
            # The leader is gone or past its deadline: nothing of the run outlives it.
            wait = leaving or not stopped_before
            why = self._stop_process(host, run.directory, run.child, wait=wait)
            if why is None:
                self._close(host, slot, run, verdict, now, tell=not leaving)
            elif why != run.going_on:
                self._keep(slot, replace(run, verdict=verdict), why)

    # Nothing of the run is left: record how it ended and settle any ScheduleRunResult.
    def _close(
        self,
        host: ScriptRunHost,
        slot: ScheduleRun,
        run: ScriptRun,
        verdict: RunVerdict,
        now: datetime,
        *,
        tell: bool,
    ) -> None:
        if verdict.state is RunState.INTERRUPTED:
            if self._end_interrupted(host, slot.owner, run.record, verdict.error or "interrupted"):
                remove_result_file(run.result_path)
                del self.runs[slot]
            return
        del self.runs[slot]
        if verdict.state is RunState.SUCCEEDED:
            raw_result, read_error = consume_result_file(run.result_path)
            outcome = decide_script_outcome(
                returncode=0, raw_result=raw_result, read_error=read_error
            )
            if outcome.state is RunState.SUCCEEDED and outcome.result is not None:
                self._close_structured(host, slot, run.record, outcome.result, now, tell=tell)
                host.wake()
                return
            reason = outcome.error or "invalid schedule result"
        else:
            remove_result_file(run.result_path)
            reason = verdict.error or "failed"
        self._close_failed(host, slot, run.record, reason, now, tell=tell)
        host.wake()

    def _close_structured(
        self,
        host: ScriptRunHost,
        slot: ScheduleRun,
        record: RunRow,
        result: ScheduleRunResult,
        now: datetime,
        *,
        tell: bool,
    ) -> None:
        if result.message is not None:
            try:
                self._deliver_script_wake(host, slot, result.message)
            except Exception as exc:
                self._close_failed(
                    host,
                    slot,
                    record,
                    f"wake delivery failed: {type(exc).__name__}: {exc}",
                    now,
                    tell=tell,
                )
                return
        ended = self._ended(host, record, RunState.SUCCEEDED, result.note)
        if not self._finish(host, slot.owner, ended):
            self.unrecorded[slot] = ended
        self._commit_script_action(host, slot, result.action, now)

    def _close_failed(
        self,
        host: ScriptRunHost,
        slot: ScheduleRun,
        record: RunRow,
        reason: str,
        now: datetime,
        *,
        tell: bool,
    ) -> None:
        error = self._failure(host, slot, reason)
        ended = self._ended(host, record, RunState.FAILED, error)
        if not self._finish(host, slot.owner, ended):
            self.unrecorded[slot] = ended
        self._settle(host, slot, error, now, tell=tell, ended=ended)

    def _deliver_script_wake(self, host: ScriptRunHost, slot: ScheduleRun, message: str) -> None:
        row = host.read_schedule(slot.owner, slot.schedule_id)
        target = resolve_wake_target(
            target_agent_uuid=row.target_agent_uuid,
            owner=slot.owner,
            creator_uuid=creator_uuid_of(row),
        )
        if target is None:
            raise ValueError("ScheduleRunResult.wake() requires a target agent")
        key = operation_key(slot.owner, slot.schedule_id, slot.nominal)
        with suppress(OperationKeyConflictError):
            if slot.owner is None:
                host.send_node(target, key, message)
            else:
                host.send_agent(slot.owner, target, key, message)

    def _commit_script_action(
        self, host: ScriptRunHost, slot: ScheduleRun, action: str, now: datetime
    ) -> None:
        try:
            with host.transaction(slot.owner) as conn:
                if action == "cancel":
                    _ = delete_schedule(conn, slot.schedule_id, host=slot.owner is None)
                    host.due[slot.owner] = next_due(conn)
                elif action == "stop":
                    set_schedule_enabled(
                        conn, slot.schedule_id, next_fire_at=None, now=now, clear_error=True
                    )
                    host.due[slot.owner] = next_due(conn)
                else:
                    set_last_error(conn, slot.schedule_id, error=None, now=now)
        except Exception as exc:
            _log.warning("The outcome of %s is not stored: %s", slot, exc)

    # meiva:note
    # Write the ends that could not be recorded. A success counts for the schedule only once it is
    # recorded, because it names the next outage.
    def _record_ends(self, host: ScriptRunHost, now: datetime) -> None:
        for slot, ended in list(self.unrecorded.items()):
            if self._finish(host, slot.owner, ended):
                del self.unrecorded[slot]
                if ended.state is RunState.SUCCEEDED:
                    self._settle(host, slot, None, now, tell=False)

    # meiva:note
    # Every settled run writes its schedule's row, a success too: the write is what the listings of
    # an `agent.db` notice, since an agent's run itself is recorded in a file.
    def _settle(
        self,
        host: ScriptRunHost,
        slot: ScheduleRun,
        error: str | None,
        now: datetime,
        *,
        tell: bool,
        ended: RunRow | None = None,
    ) -> None:
        try:
            with host.transaction(slot.owner) as conn:
                set_last_error(conn, slot.schedule_id, error=error, now=now)
                row = read_schedule(conn, slot.schedule_id)
        except Exception as exc:
            _log.warning("The outcome of %s is not stored: %s", slot, exc)
            return
        if error is None or row is None:
            return
        self.settle_failure(host, slot, row, error, now, tell=tell, ended=ended)

    def settle_failure(
        self,
        host: ScriptRunHost,
        slot: ScheduleRun,
        row: ScheduleRow,
        error: str,
        now: datetime,
        *,
        tell: bool,
        ended: RunRow | None,
    ) -> None:
        unrecorded = tuple(
            run for other, run in self.unrecorded.items() if other[:2] == (slot.owner, row.id)
        )
        settle_failure(
            scope=slot.owner,
            row=row,
            error=error,
            now=now,
            tell=tell,
            ended=ended,
            unrecorded=unrecorded,
            told=host.told,
            directory_for=lambda scope, schedule_id: directory_for(
                host.launch, host.databases, scope, schedule_id
            ),
            records_for=lambda scope: records_for(host.launch, host.databases, scope),
            transaction=host.transaction,
            due=host.due,
            send_agent=host.send_agent,
            send_node=host.send_node,
            work_dir=AGENT_WORK_DIRECTORY,
            log_file=LOG_FILE,
        )

    def _failure(self, host: ScriptRunHost, slot: ScheduleRun, verdict: str) -> str:
        try:
            log_path: Path | None = log_file_for(
                host.launch, host.databases, slot.owner, slot.schedule_id
            )
        except LookupError:
            log_path = None
        return format_failure(slot.owner, slot.schedule_id, verdict, log_path)
