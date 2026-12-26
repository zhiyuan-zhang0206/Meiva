from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import Final, Protocol
from uuid import UUID

from base.clock import Timers
from base.native_process.process_control import ProcessControl
from meiva_meta_harness.domain.inbox.host_write import MESSAGE_REFUSALS

from .plan import (
    RETRY_WINDOW,
    FireDecision,
    FireFailure,
    after_failure,
    decide_fire,
)
from .script_process import (
    RegisterProcess as RegisterProcess,
)
from .script_process import (
    RunsNotEndedError as RunsNotEndedError,
)
from .script_process import (
    ScheduleRun as ScheduleRun,
)
from .script_process import (
    ScriptAbandonedError as ScriptAbandonedError,
)
from .script_process import (
    ScriptLaunch as ScriptLaunch,
)
from .script_process import (
    operation_key as operation_key,
)
from .script_result import (
    DEFAULT_MAX_CONCURRENT_SCRIPTS,
    should_defer_for_concurrency,
)
from .script_runs import (
    AGENT_WORK_DIRECTORY as AGENT_WORK_DIRECTORY,
)
from .script_runs import (
    LOG_FILE as LOG_FILE,
)
from .script_runs import (
    SCRIPT_FILE as SCRIPT_FILE,
)
from .script_runs import (
    ScriptRunHost,
    ScriptRuns,
    log_file_for,
    records_for,
    reset_agent_breaker,
)
from .store import (
    NewSchedule,
    RunRow,
    ScheduleRow,
    advance_schedule,
    delete_schedule,
    due_schedules,
    failed_one_shots,
    format_instant,
    insert_schedule,
    next_due,
    read_schedule,
    read_schedules,
    set_schedule_enabled,
)
from .triggers import advance, first_fire

_log = logging.getLogger(__name__)

# The node's own schedules (`host.db`); an agent's schedules are keyed by its UUID.
type ScheduleScope = UUID | None


@dataclass(frozen=True, slots=True)
class ScheduleRuntimeState:
    """In-memory runtime status for one scope's schedules."""

    running_ids: frozenset[int] = frozenset()
    paused: str | None = None


EMPTY_SCHEDULE_RUNTIME: Final = ScheduleRuntimeState()

# meiva:note
# How often every active agent's `agent.db` is read again for its earliest fire. The engine is
# the only writer of schedule rows and updates its index on its own writes, so this only picks
# up a database that arrived with its agent (a transfer in) or one that was frozen.
RESCAN: Final[timedelta] = timedelta(minutes=5)
_IDLE: Final[float] = 30.0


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


# After these a fire is not tried again. Any other failure, a local one too, may pass.
_FINAL: Final = (*MESSAGE_REFUSALS, ScriptAbandonedError)


# meiva:note
# Where a fire's message goes. An AgentSchedule sends as its owner, a NodeSchedule as
# `machine-schedule:<node>`; each raises when the target's inbox did not take it, with one
# of `MESSAGE_REFUSALS` when sending the same message again cannot help. Both are idempotent by
# `key`, so a fire that is tried again, or repeated after a crash, delivers once.
class MessageSink(Protocol):
    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None: ...

    def from_node(self, target: UUID, key: str, content: str) -> None: ...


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
# `stop` end every running run `interrupted`, and one that does not end holds its schedule back.
# A schedule that starts to fail wakes its owner once: the next notice comes only after a success.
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
    on_change: Callable[[], None] = field(default=lambda: None, repr=False)
    max_concurrent_scripts: int = DEFAULT_MAX_CONCURRENT_SCRIPTS
    _lock: _WorkerLock = field(default_factory=_WorkerLock, init=False, repr=False)
    _due: dict[ScheduleScope, datetime | None] = field(default_factory=dict, init=False)
    _hold: dict[ScheduleScope, datetime] = field(default_factory=dict, init=False)
    _paused: dict[ScheduleScope, str] = field(default_factory=dict, init=False)
    _published_runtime: dict[ScheduleScope, ScheduleRuntimeState] = field(
        default_factory=dict, init=False, repr=False
    )
    _scripts: ScriptRuns = field(default_factory=ScriptRuns, init=False)
    # The outage a schedule's owner was told of, also while `owner-told.json` cannot be written.
    _told: dict[tuple[ScheduleScope, int], datetime] = field(default_factory=dict, init=False)
    _rescan_at: datetime | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.max_concurrent_scripts < 1:
            raise ValueError("max_concurrent_scripts must be >= 1")

    def _script_host(self) -> ScriptRunHost:
        return ScriptRunHost(
            databases=self.databases,
            active_agents=self.databases.active_agents,
            transaction=self._transaction,
            read_schedule=self.read,
            send_agent=self.sink.from_agent,
            send_node=self.sink.from_node,
            launch=self.launch,
            now=self.now,
            timers=self.timers,
            process_control=self.process_control,
            register_process=self.register_process,
            wake=self.wake,
            due=self._due,
            told=self._told,
        )

    def _build_runtime(self) -> dict[ScheduleScope, ScheduleRuntimeState]:
        running: dict[ScheduleScope, set[int]] = {}
        for slot in self._scripts.runs:
            running.setdefault(slot.owner, set()).add(slot.schedule_id)
        scopes = set(running) | set(self._paused)
        return {
            scope: ScheduleRuntimeState(
                running_ids=frozenset(running.get(scope, ())),
                paused=self._paused.get(scope),
            )
            for scope in scopes
        }

    def _publish_runtime(self) -> bool:
        snapshot = self._build_runtime()
        if snapshot == self._published_runtime:
            return False
        self._published_runtime = snapshot
        return True

    def runtime_state(self, scope: ScheduleScope) -> ScheduleRuntimeState:
        """Lock-free snapshot of in-memory running and paused state for one scope."""
        return self._published_runtime.get(scope, EMPTY_SCHEDULE_RUNTIME)

    @contextmanager
    def _locked_runtime(self) -> Generator[None]:
        changed = False
        try:
            with self._lock:
                try:
                    yield
                finally:
                    changed = self._publish_runtime()
        finally:
            if changed:
                self.on_change()

    # ---- lifecycle -------------------------------------------------------------------------

    def recover(self) -> None:
        """End what an earlier host left running, before anything else here starts a script. A scope
        that cannot be read now is left for the next rescan or its next script, whichever comes
        first, and holds up no other scope."""
        with self._locked_runtime():
            self._scripts.recover(self._script_host())

    def stop(self) -> None:
        with self._locked_runtime():
            self._scripts.stop(self._script_host())

    # meiva:note
    # Stop running an agent's schedules here, before it is frozen to move to another host. The
    # schedules and their directories move with it and go on there. A run that may still go on here
    # refuses the move: the other host would start a second one beside it.
    def release(self, agent: UUID) -> None:
        with self._locked_runtime():
            self._scripts.release(self._script_host(), agent)
            _ = self._due.pop(agent, None)
            # Its directory says what it was told; it may succeed elsewhere and come back.
            self._told = {key: out for key, out in self._told.items() if key[0] != agent}

    # ---- the tick --------------------------------------------------------------------------

    def tick(self) -> float:
        with self._locked_runtime():
            now = self.now()
            if self._rescan_at is None or now >= self._rescan_at:
                self._rescan(now)
            self._scripts.observe(self._script_host(), now)
            for scope, due in list(self._due.items()):
                held = self._hold.get(scope)
                if due is None or due > now or (held is not None and held > now):
                    continue
                self._fire_scope(scope, now)
            return self._sleep(self.now())

    def _sleep(self, now: datetime) -> float:
        heads = [due for due in self._due.values() if due is not None]
        if self._scripts.runs:
            heads.append(now + timedelta(seconds=1))
        if self._rescan_at is not None:
            heads.append(self._rescan_at)
        if not heads:
            return _IDLE
        return min(_IDLE, max(0.2, (min(heads) - now).total_seconds()))

    def trouble(self) -> str | None:
        """What holds schedules back now, one reason for each scope; the others go on."""
        with self._lock:
            held = {**self._paused, **self._scripts.unrecovered}
            alive = self._scripts.alive_reasons()
        reasons = [f"{scope or 'this node'}: {why}" for scope, why in held.items()]
        return "; ".join((*reasons, *alive)) or None

    def reload(self) -> None:
        """Read every schedule again now: rows changed that this engine did not write."""
        with self._lock:
            self._rescan_at = None
        self.wake()

    def _rescan(self, now: datetime) -> None:
        host = self._script_host()
        self._scripts.recover_active(host)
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
                self._scripts.settle_failure(
                    host,
                    ScheduleRun(scope, row.id, row.trigger.run_at),
                    row,
                    row.last_error,
                    now,
                    tell=True,
                    ended=None,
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
        running = self._scripts.is_running(scope, row.id)
        decision = decide_fire(next_fire_at=row.next_fire_at, running=running, now=now)
        if decision is FireDecision.NOT_DUE:
            return
        if (
            decision is FireDecision.FIRE
            and row.action == "script"
            and should_defer_for_concurrency(
                active_scripts=len(self._scripts.runs),
                max_concurrent=self.max_concurrent_scripts,
            )
        ):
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
            self._scripts.settle_failure(
                self._script_host(), slot, row, error, self.now(), tell=True, ended=None
            )

    def _attempt(
        self, slot: ScheduleRun, row: ScheduleRow, decision: FireDecision, now: datetime
    ) -> FireFailure | None:
        host = self._script_host()
        if row.action == "script":
            try:
                known = self._scripts.earlier_run(host, slot)
            except RunsNotEndedError as exc:
                return FireFailure(str(exc), held=True)
            if isinstance(known, RunRow):
                return self._scripts.after_recorded(host, slot, known)
            if known is not None:
                return FireFailure(known, skipped=True, held=True)
        try:
            if decision is FireDecision.SKIP_OVERRUN:
                return FireFailure("overrun: the previous run was still running", skipped=True)
            self._deliver(slot.owner, row, slot.nominal, now)
        except Exception as exc:
            return FireFailure(f"{type(exc).__name__}: {exc}", final=isinstance(exc, _FINAL))
        return None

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
        self._scripts.start(self._script_host(), ScheduleRun(scope, row.id, nominal), row, now)

    def running_slot(self, pid: int) -> ScheduleRun | None:
        with self._lock:
            return self._scripts.running_slot(pid)

    def workspace(self, owner: UUID) -> Path:
        return self.launch.agent_workspace(owner)

    def log_file(self, scope: ScheduleScope, schedule_id: int) -> Path:
        return log_file_for(self.launch, self.databases, scope, schedule_id)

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
        return rows, self._scripts.running_ids(scope)

    def runs(self, scope: ScheduleScope, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
        return records_for(self.launch, self.databases, scope).recent(schedule_id, limit=limit)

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
        with self._lock:
            with self._transaction(scope) as conn:
                row = read_schedule(conn, schedule_id)
                if row is None:
                    raise ScheduleNotFoundError(f"Unknown schedule_id: {schedule_id}")
                now = self.now()
                upcoming = first_fire(row.trigger, now=now) if enabled else None
                run_at = None
                if upcoming is not None and upcoming < now:
                    upcoming = now
                    run_at = None if _is_pending(row, now) else now
                stopped_one_shot = not enabled and row.enabled and row.trigger.kind == "at"
                cleared_breaker = (
                    enabled
                    and not row.enabled
                    and (row.last_error or "").startswith("circuit breaker tripped")
                )
                set_schedule_enabled(
                    conn,
                    schedule_id,
                    next_fire_at=upcoming,
                    now=now,
                    run_at=run_at,
                    # Its owner or the user ended the tries or re-enabled after a breaker trip.
                    clear_error=stopped_one_shot or cleared_breaker,
                )
                self._due[scope] = next_due(conn)
                updated = read_schedule(conn, schedule_id)
            if updated is None:
                raise RuntimeError("updated schedule is unreadable")
            if enabled:
                reset_agent_breaker(self.launch, scope, row)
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
        with self._locked_runtime():
            row = self.read(scope, schedule_id)
            # First: it may find that a run of an earlier host goes on.
            if row.action == "script":
                self._scripts.require_recovered(self._script_host(), scope)
            if self._scripts.is_running(scope, schedule_id):
                raise ValueError(f"schedule {schedule_id} is already running")
            now = self.now()
            self._deliver(scope, row, now, now)
            self.wake()
            return self.read(scope, schedule_id)
