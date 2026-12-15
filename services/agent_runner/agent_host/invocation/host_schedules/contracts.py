from __future__ import annotations

import json
from contextlib import AbstractContextManager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal, Protocol
from uuid import UUID

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.web.placement import PlacementStatus
from base.api_contracts.web.schedules import ScheduleRunView, TriggerKind
from base.daemon.schedules.occurrence import CustodyGate, OccurrenceKey
from base.daemon.schedules.owner_definition import OwnerScheduleDefinition, read_owner_schedules
from base.daemon.schedules.owner_read import ScheduleReadRow, read_local_schedule_rows
from base.daemon.schedules.owner_read_store import (
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    ScheduleRuntimeRun,
)

HOST_SCHEDULES_LIST_PATH = "/owner-local/host-schedules"
HOST_SCHEDULES_ITEM_PATH = "/owner-local/host-schedules/item"
HOST_SCHEDULES_START_PATH = "/owner-local/host-schedules/start"
HOST_SCHEDULES_STOP_PATH = "/owner-local/host-schedules/stop"
HOST_SCHEDULES_RUN_NOW_PATH = "/owner-local/host-schedules/run-now"
HOST_SCHEDULES_DELETE_PATH = "/owner-local/host-schedules/delete"
HOST_SCHEDULES_RUNS_PATH = "/owner-local/host-schedules/runs"
HOST_SCHEDULES_LOGS_PATH = "/owner-local/host-schedules/logs"
HOST_SCHEDULES_PEER_PATH = "/owner-local/host-schedules-peer"

JSON_MEDIA = "application/json"
_LOG_TAIL_MAX_BYTES = 512 * 1024
_RUNS_ADAPTER = TypeAdapter(tuple[ScheduleRunView, ...])

type HostScheduleScope = Literal["machine", "local_agent", "external"]
type HostScheduleAction = Literal[
    "list", "get", "start", "stop", "run_now", "delete", "runs", "logs"
]
type RouteAnswer = tuple[int, bytes, str]


class ScheduleConflictError(RuntimeError): ...


class ScheduleHostPort[ScopeKey: UUID | str](Protocol):
    def schedule_state(self, scope_key: ScopeKey, /) -> Path: ...

    def schedule_transaction(
        self, scope_key: ScopeKey, /, *, write: bool
    ) -> AbstractContextManager[tuple[Connection, CustodyGate]]: ...


class ExternalScheduleBackend(Protocol):
    async def list_entries(self) -> tuple[HostScheduleEntry, ...]: ...

    async def get_entry(self, schedule_id: int) -> HostScheduleEntry | None: ...

    async def manage_entry(
        self, schedule_id: int, action: Literal["enable", "disable", "cancel", "run_now"]
    ) -> HostScheduleEntry: ...


def format_schedule_key(
    host: str, scope: HostScheduleScope, schedule_id: int, scope_agent: str | None = None
) -> str:
    return f"{host}:{scope}:{scope_agent or ''}:{schedule_id}"


class HostScheduleEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schedule_key: str
    host: str
    scope: HostScheduleScope
    scope_agent: str | None = None
    id: int
    name: str
    description: str | None = None
    command: str = "python schedule.py"
    enabled: bool
    status: str
    last_error: str | None = None
    created_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    machine: str
    agent_id: int | None = None
    created_by_agent_id: int | None = None
    plugin_name: str | None = None
    managed: bool
    trigger_kind: TriggerKind
    run_at: AwareDatetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str
    timeout_seconds: int
    next_launch_at: AwareDatetime | None = None
    placement_status: PlacementStatus = "ok"
    placement_reason: str | None = None


class HostSchedulesSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    observed_at: AwareDatetime
    schedules: tuple[HostScheduleEntry, ...]
    unavailable_nodes: tuple[str, ...] = ()


class HostScheduleTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str = Field(min_length=1, max_length=128)
    scope: HostScheduleScope
    id: int = Field(gt=0, le=2**63 - 1)
    scope_agent: UUID7 | None = None

    @model_validator(mode="after")
    def _validate_scope(self) -> HostScheduleTarget:
        if self.host.strip() != self.host:
            raise ValueError("host must not contain outer whitespace")
        if self.scope == "local_agent" and self.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        if self.scope != "local_agent" and self.scope_agent is not None:
            raise ValueError("only local_agent schedules accept scope_agent")
        return self


class HostScheduleRunsQuery(HostScheduleTarget):
    limit: int = Field(default=50, ge=1, le=200)


class HostScheduleLogsQuery(HostScheduleTarget):
    lines: int = Field(default=200, ge=1, le=2000)


class HostSchedulePeerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    action: HostScheduleAction
    target: HostScheduleTarget | None = None
    limit: int = Field(default=50, ge=1, le=200)
    lines: int = Field(default=200, ge=1, le=2000)

    @model_validator(mode="after")
    def _validate_request(self) -> HostSchedulePeerRequest:
        if (self.action == "list") != (self.target is None):
            raise ValueError("list takes no target; all other actions require one")
        return self


def json_reply(status: int, payload: object) -> RouteAnswer:
    if isinstance(payload, BaseModel):
        return status, payload.model_dump_json().encode(), JSON_MEDIA
    return status, json.dumps(payload).encode(), JSON_MEDIA


def dump_runs_json(runs: tuple[ScheduleRunView, ...]) -> bytes:
    return _RUNS_ADAPTER.dump_json(runs)


def _read_row_meta(
    read_row: ScheduleReadRow | None, definition: OwnerScheduleDefinition, prefix: str
) -> tuple[str, str | None, str, str | None, datetime | None, datetime | None, int | None]:
    if read_row is None:
        fallback_status = "scheduled" if definition.enabled else "stopped"
        return (
            f"{prefix}-{definition.schedule_id}",
            None,
            fallback_status,
            None,
            None,
            None,
            None,
        )
    last_err = None if read_row.last_error is None else read_row.last_error.value
    return (
        read_row.name,
        read_row.description,
        read_row.status,
        last_err,
        read_row.created_at,
        read_row.updated_at,
        read_row.created_by_agent_id,
    )


def format_local_entry(
    definition: OwnerScheduleDefinition,
    read_row: ScheduleReadRow | None,
    *,
    host: str,
    scope: Literal["machine", "local_agent"],
    scope_agent: str | None,
    alias: int | None,
    paused: bool,
) -> HostScheduleEntry:
    prefix = "machine-schedule" if scope == "machine" else "local-schedule"
    name, desc, status, last_err, created_at, updated_at, creator = _read_row_meta(
        read_row, definition, prefix
    )
    placement_status: PlacementStatus = "paused" if paused else "ok"
    return HostScheduleEntry(
        schedule_key=format_schedule_key(host, scope, definition.schedule_id, scope_agent),
        host=host,
        scope=scope,
        scope_agent=scope_agent,
        id=definition.schedule_id,
        name=name,
        description=desc,
        command="python schedule.py" if definition.wake is None else "wake",
        enabled=definition.enabled,
        status=status,
        last_error=last_err,
        created_at=created_at,
        updated_at=updated_at,
        machine=host,
        agent_id=alias if scope == "local_agent" else None,
        created_by_agent_id=creator,
        managed=True,
        trigger_kind=definition.trigger_kind,
        run_at=definition.run_at,
        cron_expr=definition.cron_expr,
        interval_seconds=definition.interval_seconds,
        timezone=definition.timezone,
        timeout_seconds=definition.timeout_seconds,
        next_launch_at=definition.next_launch_at,
        placement_status=placement_status,
        placement_reason="Host schedule custody is paused" if paused else None,
    )


def read_entries_from_conn(
    conn: Connection,
    *,
    host: str,
    scope: Literal["machine", "local_agent"],
    scope_agent: str | None,
    alias: int | None,
    generation: int,
    paused: bool,
) -> tuple[HostScheduleEntry, ...]:
    definitions = read_owner_schedules(conn)
    if not definitions:
        return ()
    try:
        facts = read_local_schedule_rows(
            conn,
            machine=host,
            owner_agent_id=alias,
            generation=generation,
            paused=paused,
        )
        by_id = {row.id: row for row in facts.rows}
    except (ScheduleReadUnavailableError, SQLiteError, ValueError):
        by_id = {}
    return tuple(
        format_local_entry(
            defn,
            by_id.get(defn.schedule_id),
            host=host,
            scope=scope,
            scope_agent=scope_agent,
            alias=alias,
            paused=paused,
        )
        for defn in definitions
    )


def run_key_for(
    scope_key: UUID | str, schedule_id: str, nominal_fire_at: datetime, generation: int
) -> str:
    key = OccurrenceKey(schedule_id, nominal_fire_at)
    identity = f"{scope_key}:{key.schedule_id}:{key.nominal_fire_at_iso}:{generation}"
    return sha256(identity.encode("ascii")).hexdigest()


def format_run_view(
    scope_key: UUID | str, run: ScheduleRuntimeRun, *, alias: int | None
) -> ScheduleRunView:
    run_key = run_key_for(scope_key, run.schedule_id, run.nominal_fire_at, run.generation)
    ok = None if run.outcome is None else run.outcome is ScheduleOutcome.SUCCEEDED
    note = None if run.outcome in (None, ScheduleOutcome.SUCCEEDED) else run.outcome.value
    return ScheduleRunView(
        id=int(run_key[:12], 16) + 1,
        ran_at=run.admitted_at,
        ok=ok,
        agent_id=alias,
        note=note,
        scheduled_for=run.nominal_fire_at,
    )


def read_tail_lines(path: Path, *, lines: int) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size > _LOG_TAIL_MAX_BYTES:
            _ = stream.seek(size - _LOG_TAIL_MAX_BYTES)
            raw = stream.read()
            _, _, trimmed = raw.partition(b"\n")
            text = trimmed.decode("utf-8", errors="replace")
        else:
            text = stream.read().decode("utf-8", errors="replace")
    return text.splitlines()[-lines:]


def parse_external_datetime(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def build_external_entry(
    host: str,
    *,
    schedule_id: int,
    name: str,
    description: str | None,
    trigger_kind: TriggerKind,
    enabled: bool,
    status: str,
    last_error: str | None,
    created_at: str,
    updated_at: str,
    machine: str,
    creator_alias: int | None,
    run_at: str | None,
    cron_expr: str | None,
    interval_seconds: int | None,
    timezone: str,
    timeout_seconds: int,
    next_launch_at: str | None,
) -> HostScheduleEntry:
    return HostScheduleEntry(
        schedule_key=format_schedule_key(host, "external", schedule_id),
        host=host,
        scope="external",
        scope_agent=None,
        id=schedule_id,
        name=name,
        description=description,
        command="message",
        enabled=enabled,
        status=status,
        last_error=last_error,
        created_at=parse_external_datetime(created_at),
        updated_at=parse_external_datetime(updated_at),
        machine=machine,
        agent_id=None,
        created_by_agent_id=creator_alias,
        managed=False,
        trigger_kind=trigger_kind,
        run_at=parse_external_datetime(run_at),
        cron_expr=cron_expr,
        interval_seconds=interval_seconds,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        next_launch_at=parse_external_datetime(next_launch_at),
    )
