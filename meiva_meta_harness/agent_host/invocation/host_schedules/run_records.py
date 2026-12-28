# meiva:note
# Where the script runs of one schedule scope are recorded and where they work. The engine starts,
# ends, recovers and lists runs only through `RunRecords`. The machine's runs are rows of
# `host.db`. An Agent's are a file in each schedule's directory, under its workspace: they move
# with the Agent, and `schedule_runs` has no owner column to tell its ids from the machine's.
# meiva:link docs/decisions/agents/scheduling/2026-12-24-agent-script-schedules.md

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from pathlib import Path
from sqlite3 import Connection
from typing import Protocol

from .plan import RunState
from .run_files import RunHistory, read_history, schedule_directories, write_history
from .store import (
    RUNS_KEPT,
    RunRow,
    delete_run,
    finish_run,
    recent_runs,
    running_runs,
    set_run_process,
    start_run,
)


class HostDatabase(Protocol):
    def host_transaction(self, *, write: bool) -> AbstractContextManager[Connection]: ...


class RunRecords(Protocol):
    # The directory that holds one work directory per schedule.
    @property
    def root(self) -> Path: ...

    # Record a run that is about to start, then its process; or take back one that never started.
    def start(self, run: RunRow) -> None: ...

    def launched(self, run: RunRow) -> None: ...

    def withdraw(self, run: RunRow) -> None: ...

    def finish(self, run: RunRow) -> None: ...

    def running(self) -> tuple[RunRow, ...]: ...

    def recent(self, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]: ...


@dataclass(frozen=True, slots=True)
class MachineRuns:
    root: Path
    databases: HostDatabase

    def start(self, run: RunRow) -> None:
        with self.databases.host_transaction(write=True) as conn:
            start_run(conn, run.schedule_id, run.nominal_fire_at, pgid=run.pgid, now=run.started_at)

    def launched(self, run: RunRow) -> None:
        with self.databases.host_transaction(write=True) as conn:
            set_run_process(conn, run.schedule_id, run.nominal_fire_at, pgid=run.pgid)

    def withdraw(self, run: RunRow) -> None:
        with self.databases.host_transaction(write=True) as conn:
            delete_run(conn, run.schedule_id, run.nominal_fire_at)

    def finish(self, run: RunRow) -> None:
        if run.finished_at is None:
            raise ValueError("a finished run has an end")
        with self.databases.host_transaction(write=True) as conn:
            finish_run(
                conn,
                run.schedule_id,
                run.nominal_fire_at,
                state=run.state,
                error=run.error,
                now=run.finished_at,
            )

    def running(self) -> tuple[RunRow, ...]:
        with self.databases.host_transaction(write=False) as conn:
            return running_runs(conn)

    def recent(self, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
        with self.databases.host_transaction(write=False) as conn:
            return recent_runs(conn, schedule_id, limit=limit)


@dataclass(frozen=True, slots=True)
class AgentRuns:
    root: Path

    def _directory(self, schedule_id: int) -> Path:
        return self.root / str(schedule_id)

    def start(self, run: RunRow) -> None:
        directory = self._directory(run.schedule_id)
        self._add(directory, read_history(directory), run)

    @staticmethod
    def _add(directory: Path, history: RunHistory, run: RunRow) -> None:
        # The last success stays, since it names the outage that lasts since then.
        success = next((old for old in history.runs if old.state is RunState.SUCCEEDED), None)
        runs = (run, *history.runs)[:RUNS_KEPT]
        if success is not None and success not in runs:
            runs = (*runs[:-1], success)
        write_history(directory, history.model_copy(update={"runs": runs}))

    def launched(self, run: RunRow) -> None:
        self._replace(run, (run,))

    def withdraw(self, run: RunRow) -> None:
        self._replace(run, ())

    # The run may have removed the history it was in; how it ended still counts for the next outage.
    def finish(self, run: RunRow) -> None:
        directory = self._directory(run.schedule_id)
        history = read_history(directory)
        if any(known.nominal_fire_at == run.nominal_fire_at for known in history.runs):
            self._replace(run, (run,))
        else:
            self._add(directory, history, run)

    def _replace(self, run: RunRow, by: tuple[RunRow, ...]) -> None:
        directory = self._directory(run.schedule_id)
        history = read_history(directory)
        runs = tuple(
            kept
            for known in history.runs
            for kept in (by if known.nominal_fire_at == run.nominal_fire_at else (known,))
        )
        write_history(directory, history.model_copy(update={"runs": runs}))

    def running(self) -> tuple[RunRow, ...]:
        return tuple(
            replace(run, schedule_id=schedule_id)
            for schedule_id, directory in schedule_directories(self.root).items()
            for run in read_history(directory).runs
            if run.state is RunState.RUNNING
        )

    def recent(self, schedule_id: int, *, limit: int) -> tuple[RunRow, ...]:
        return read_history(self._directory(schedule_id)).runs[:limit]

    def reset_breaker(self, schedule_id: int) -> None:
        directory = self._directory(schedule_id)
        history = read_history(directory)
        cutoff = max(
            (run.nominal_fire_at for run in history.runs if run.state is not RunState.RUNNING),
            default=None,
        )
        if cutoff is None or cutoff == history.breaker_reset_after:
            return
        write_history(directory, history.model_copy(update={"breaker_reset_after": cutoff}))
