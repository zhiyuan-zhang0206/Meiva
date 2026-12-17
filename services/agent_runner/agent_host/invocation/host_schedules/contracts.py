from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.web.placement import PlacementStatus
from base.api_contracts.web.schedules import (
    HostScheduleEntry as HostScheduleEntry,
)
from base.api_contracts.web.schedules import (
    HostScheduleScope as HostScheduleScope,
)
from base.api_contracts.web.schedules import (
    HostScheduleScopeIssue as HostScheduleScopeIssue,
)
from base.api_contracts.web.schedules import (
    HostSchedulesSnapshot as HostSchedulesSnapshot,
)
from base.api_contracts.web.schedules import (
    HostScheduleTarget as HostScheduleTarget,
)
from base.api_contracts.web.schedules import ScheduleRunView

from .plan import RunState
from .store import RunRow, ScheduleRow

HOST_SCHEDULES_LIST_PATH = "/host-local/host-schedules"
HOST_SCHEDULES_ITEM_PATH = "/host-local/host-schedules/item"
HOST_SCHEDULES_START_PATH = "/host-local/host-schedules/start"
HOST_SCHEDULES_STOP_PATH = "/host-local/host-schedules/stop"
HOST_SCHEDULES_RUN_NOW_PATH = "/host-local/host-schedules/run-now"
HOST_SCHEDULES_DELETE_PATH = "/host-local/host-schedules/delete"
HOST_SCHEDULES_RUNS_PATH = "/host-local/host-schedules/runs"
HOST_SCHEDULES_LOGS_PATH = "/host-local/host-schedules/logs"
HOST_SCHEDULES_PEER_PATH = "/host-local/host-schedules-peer"

JSON_MEDIA = "application/json"
_LOG_TAIL_MAX_BYTES = 512 * 1024
_RUNS_ADAPTER = TypeAdapter(tuple[ScheduleRunView, ...])

type HostScheduleAction = Literal[
    "list", "get", "start", "stop", "run_now", "delete", "runs", "logs"
]
type RouteAnswer = tuple[int, bytes, str]


class ScheduleConflictError(RuntimeError): ...


def format_schedule_key(
    host: str, scope: HostScheduleScope, schedule_id: int, scope_agent: str | None = None
) -> str:
    return f"{host}:{scope}:{scope_agent or ''}:{schedule_id}"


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


def _creator_uuid(created_by: str | None) -> str | None:
    if created_by is None:
        return None
    kind, _, uuid = created_by.partition(":")
    return uuid if kind in {"agent", "external"} and uuid else None


# meiva:note
# One schedule row in the entry the CLI and web list. A node row is scope `machine` and an
# agent's row is `local_agent`. The status is `running` while a script run is running, else
# `scheduled` for an enabled schedule and `stopped` for the others; the last refusal passes
# through as `last_error`. A schedule whose whole scope the engine paused is `paused`, with the
# reason as its `last_error`, so no reason a schedule does not fire is invisible.
def entry_of(
    row: ScheduleRow,
    *,
    host: str,
    scope_agent: str | None,
    alias: int | None,
    creator_alias: int | None,
    running: bool,
    paused: str | None = None,
) -> HostScheduleEntry:
    scope: HostScheduleScope = "machine" if scope_agent is None else "local_agent"
    status = (
        "running"
        if running
        else "paused"
        if paused is not None and row.enabled
        else "scheduled"
        if row.enabled
        else "stopped"
    )
    placement_status: PlacementStatus = "ok"
    trigger = row.trigger
    return HostScheduleEntry(
        schedule_key=format_schedule_key(host, scope, row.id, scope_agent),
        host=host,
        scope=scope,
        scope_agent=scope_agent,
        id=row.id,
        name=row.name,
        description=row.description,
        command="python schedule.py" if row.action == "script" else "message",
        enabled=row.enabled,
        status=status,
        last_error=paused if paused is not None and row.enabled else row.last_error,
        created_at=row.created_at,
        updated_at=row.updated_at,
        machine=host,
        agent_id=alias,
        created_by_agent_id=creator_alias,
        managed=True,
        trigger_kind=trigger.kind,
        run_at=trigger.run_at,
        cron_expr=trigger.cron_expr,
        interval_seconds=trigger.interval_seconds,
        timezone=trigger.timezone,
        timeout_seconds=row.timeout_seconds,
        next_launch_at=row.next_fire_at,
        placement_status=placement_status,
    )


def creator_uuid_of(row: ScheduleRow) -> str | None:
    return _creator_uuid(row.created_by)


# meiva:note
# A script run in the shape `meiva schedules runs` lists. The id is stable for a slot, derived
# from the schedule id and the nominal instant.
def run_view_of(run: RunRow, *, alias: int | None) -> ScheduleRunView:
    identity = f"{run.schedule_id}:{run.nominal_fire_at.isoformat()}"
    ok = None if run.state is RunState.RUNNING else run.state is RunState.SUCCEEDED
    note = (
        None
        if run.state in {RunState.RUNNING, RunState.SUCCEEDED}
        else run.error or run.state.value
    )
    return ScheduleRunView(
        id=int(sha256(identity.encode("ascii")).hexdigest()[:12], 16) + 1,
        ran_at=run.started_at,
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
