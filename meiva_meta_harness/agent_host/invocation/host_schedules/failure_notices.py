# meiva:note
# Failure formatting, outage naming, idempotent owner notices, and the agent-script
# circuit breaker for `HostScheduleEngine`. Keeps "when to fire/stop" in `engine.py`
# separate from "how failures are summarized and reported once per outage".

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Final
from uuid import UUID

from meiva_meta_harness.domain.inbox.host_write import OperationKeyConflictError

from .plan import RunState
from .run_files import read_history, read_told, write_told
from .run_records import AgentRuns, RunRecords
from .script_process import operation_key
from .script_result import AGENT_FAILURE_BREAKER_THRESHOLD, should_trip_circuit_breaker
from .store import (
    RUNS_KEPT,
    RunRow,
    ScheduleRow,
    creator_uuid_of,
    next_due,
    set_last_error,
    set_schedule_enabled,
)

_log = logging.getLogger(__name__)

_FAILURE_TAIL_LINES: Final[int] = 20
_FAILURE_TAIL_BYTES: Final[int] = 2000


def log_tail(path: Path) -> str:
    """Return the bounded tail of a script's `latest.log`, or empty text if unreadable."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            _ = stream.seek(max(0, size - _FAILURE_TAIL_BYTES))
            raw = stream.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").strip().splitlines()
    return "\n".join(lines[-_FAILURE_TAIL_LINES:])


def failure_notice(row: ScheduleRow, error: str, *, work_dir: str, log_file: str) -> str:
    """Format the one-per-outage notice sent when a schedule begins failing."""
    name = f"schedule {row.id} ({row.name})"
    if row.action == "message":
        what = f"Your {name} did not deliver its message to agent {row.target_agent_uuid}: {error}"
    else:
        log = f"{work_dir}/{row.id}/{log_file} in your workspace"
        what = f"The script of your {name} failed: {error}\n\nIts output is in {log}."
    if row.trigger.kind == "at":
        after = "It was due once and is now stopped. Start it again to repeat it at once."
    else:
        after = (
            "The schedule keeps its times. You are not told of further failures until it succeeds."
        )
    return f"{what}\n\n{after}"


def circuit_open_notice(row: ScheduleRow, error: str, *, work_dir: str, log_file: str) -> str:
    """Format the notice sent once when consecutive failures auto-disable an agent script."""
    return (
        f"Your schedule {row.id} ({row.name}) was disabled after "
        f"{AGENT_FAILURE_BREAKER_THRESHOLD} consecutive failures: {error}\n\n"
        f"Its output is in {work_dir}/{row.id}/{log_file} in your workspace. "
        "Fix the script and re-enable it when ready."
    )


def format_failure(
    scope: UUID | None, schedule_id: int, verdict: str, log_path: Path | None
) -> str:
    """Append the bounded log tail to a failure verdict and emit a host warning."""
    tail = "" if log_path is None else log_tail(log_path)
    error = verdict if not tail else f"{verdict}: {tail}"
    _log.warning("Schedule %s of %s failed: %s", schedule_id, scope or "node", error)
    return error


def outage_of(
    row: ScheduleRow,
    *,
    unrecorded: tuple[RunRow, ...],
    recent: tuple[RunRow, ...],
) -> datetime:
    """Return the outage anchor: `run_at` for one-shots, else last success or creation."""
    if row.trigger.run_at is not None:
        return row.trigger.run_at
    if row.action == "message":
        return row.last_fired_at or row.created_at
    successes = (
        run.nominal_fire_at for run in (*unrecorded, *recent) if run.state is RunState.SUCCEEDED
    )
    return next(successes, row.created_at)


def send_failure_notice(
    *,
    scope: UUID | None,
    row: ScheduleRow,
    error: str,
    directory: Path,
    outage: datetime,
    told: dict[tuple[UUID | None, int], datetime],
    send_agent: Callable[[UUID, UUID, str, str], None],
    send_node: Callable[[UUID, str, str], None],
    work_dir: str,
    log_file: str,
) -> None:
    """Deliver at most one `:failed` notice per outage and record it in `owner-told.json`."""
    creator = creator_uuid_of(row)
    if scope is None and creator is None:
        return
    try:
        if outage in (told.get((scope, row.id)), read_told(directory)):
            return
        key = f"{operation_key(scope, row.id, outage)}:failed"
        body = failure_notice(row, error, work_dir=work_dir, log_file=log_file)
        with suppress(OperationKeyConflictError):
            if scope is not None:
                send_agent(scope, scope, key, body)
            elif creator is not None:
                send_node(UUID(creator), key, body)
    except Exception as exc:
        _log.warning("The owner of (%s, %s) was not told that it fails: %s", scope, row.id, exc)
        return
    told[scope, row.id] = outage
    try:
        write_told(directory, outage)
    except OSError as exc:
        _log.warning("The notice about (%s, %s) is not recorded: %s", scope, row.id, exc)


def _breaker_reset_after(records: RunRecords, schedule_id: int) -> datetime | None:
    if not isinstance(records, AgentRuns):
        return None
    try:
        return read_history(records.root / str(schedule_id)).breaker_reset_after
    except OSError:
        return None


def _outage_anchor(
    row: ScheduleRow,
    *,
    records: RunRecords,
    unrecorded: tuple[RunRow, ...],
    recent: tuple[RunRow, ...],
) -> datetime:
    outage = outage_of(row, unrecorded=unrecorded, recent=recent)
    reset_after = _breaker_reset_after(records, row.id)
    return max(outage, reset_after) if reset_after is not None else outage


def breaker_is_due(row: ScheduleRow, ended: RunRow, records: RunRecords) -> bool:
    """Whether an enabled `AgentSchedule` failed often enough in a row to be disabled."""
    if not row.enabled:
        return False
    try:
        recent = records.recent(row.id, limit=RUNS_KEPT)
    except (LookupError, OSError):
        recent = ()
    reset_after = _breaker_reset_after(records, row.id)
    runs = (ended, *(r for r in recent if r.nominal_fire_at != ended.nominal_fire_at))
    if reset_after is not None:
        runs = tuple(r for r in runs if r.nominal_fire_at > reset_after)
    return should_trip_circuit_breaker(
        is_agent_schedule=True, states=tuple(run.state for run in runs)
    )


def open_agent_breaker(
    *,
    owner: UUID,
    row: ScheduleRow,
    error: str,
    now: datetime,
    transaction: Callable[[UUID], AbstractContextManager[Connection]],
    due: dict[UUID | None, datetime | None],
) -> None:
    """Disable an `AgentSchedule` and store why."""
    breaker_error = (
        f"circuit breaker tripped after {AGENT_FAILURE_BREAKER_THRESHOLD} "
        f"consecutive failures: {error}"
    )
    try:
        with transaction(owner) as conn:
            set_schedule_enabled(conn, row.id, next_fire_at=None, now=now)
            set_last_error(conn, row.id, error=breaker_error, now=now)
            due[owner] = next_due(conn)
    except Exception as exc:
        _log.warning("Circuit breaker for (%s, %s) could not disable row: %s", owner, row.id, exc)


def send_circuit_open_notice(
    *,
    owner: UUID,
    row: ScheduleRow,
    error: str,
    outage: datetime,
    send_agent: Callable[[UUID, UUID, str, str], None],
    work_dir: str,
    log_file: str,
) -> bool:
    """Deliver one idempotent `:circuit_open` notice; returns whether the owner has it."""
    try:
        key = f"{operation_key(owner, row.id, outage)}:circuit_open"
        body = circuit_open_notice(row, error, work_dir=work_dir, log_file=log_file)
        with suppress(OperationKeyConflictError):
            send_agent(owner, owner, key, body)
    except Exception as exc:
        _log.warning(
            "The owner of (%s, %s) was not told of circuit breaker: %s", owner, row.id, exc
        )
        return False
    return True


# meiva:note
# The breaker opens only once its owner is told: a disabled schedule has no later failure that would
# report it. While the owner cannot be told, also as the host stops, the schedule goes on and its
# next failure tries again.
def settle_failure(
    *,
    scope: UUID | None,
    row: ScheduleRow,
    error: str,
    now: datetime,
    tell: bool,
    ended: RunRow | None,
    unrecorded: tuple[RunRow, ...],
    told: dict[tuple[UUID | None, int], datetime],
    directory_for: Callable[[UUID | None, int], Path],
    records_for: Callable[[UUID | None], RunRecords],
    transaction: Callable[[UUID | None], AbstractContextManager[Connection]],
    due: dict[UUID | None, datetime | None],
    send_agent: Callable[[UUID, UUID, str, str], None],
    send_node: Callable[[UUID, str, str], None],
    work_dir: str,
    log_file: str,
) -> None:
    """Open the agent circuit breaker when due, else deliver the one-per-outage failure notice."""
    if not tell:
        return
    if scope is not None and ended is not None:
        try:
            records = records_for(scope)
        except LookupError:
            records = None
        if records is not None and breaker_is_due(row, ended, records):
            try:
                recent = () if row.action == "message" else records.recent(row.id, limit=RUNS_KEPT)
                outage = _outage_anchor(row, records=records, unrecorded=unrecorded, recent=recent)
            except Exception as exc:
                _log.warning("The outage of (%s, %s) is unreadable: %s", scope, row.id, exc)
                return
            if send_circuit_open_notice(
                owner=scope,
                row=row,
                error=error,
                outage=outage,
                send_agent=send_agent,
                work_dir=work_dir,
                log_file=log_file,
            ):
                open_agent_breaker(
                    owner=scope, row=row, error=error, now=now, transaction=transaction, due=due
                )
            return
    try:
        directory = directory_for(scope, row.id)
        records = records_for(scope)
        recent = () if row.action == "message" else records.recent(row.id, limit=RUNS_KEPT)
        outage = _outage_anchor(row, records=records, unrecorded=unrecorded, recent=recent)
    except Exception as exc:
        _log.warning("The owner of (%s, %s) was not told that it fails: %s", scope, row.id, exc)
        return
    send_failure_notice(
        scope=scope,
        row=row,
        error=error,
        directory=directory,
        outage=outage,
        told=told,
        send_agent=send_agent,
        send_node=send_node,
        work_dir=work_dir,
        log_file=log_file,
    )
