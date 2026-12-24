from __future__ import annotations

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

from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleEntry as HostScheduleEntry,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleLogsQuery as HostScheduleLogsQuery,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleRunsQuery as HostScheduleRunsQuery,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleScope as HostScheduleScope,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleScopeIssue as HostScheduleScopeIssue,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostSchedulesSnapshot as HostSchedulesSnapshot,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleTarget as HostScheduleTarget,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
    schedule_key,
)
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

from .plan import RunState
from .store import RunRow, ScheduleRow

HOST_SCHEDULES_PEER_PATH = "/host-local/host-schedules-peer"
# Served by the control listener only (loopback, local token): a script is arbitrary code.
HOST_SCHEDULES_CREATE_PATH = "/host-local/host-schedules/create"

JSON_MEDIA = "application/json"
_LOG_TAIL_MAX_BYTES = 512 * 1024
_RUNS_ADAPTER = TypeAdapter(tuple[ScheduleRunView, ...])

type HostScheduleAction = Literal[
    "list", "get", "start", "stop", "run_now", "delete", "runs", "logs"
]
type RouteAnswer = tuple[int, bytes, str]


class ScheduleConflictError(RuntimeError): ...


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


class HostSchedulePeerEnvelope(HostSchedulePeerRequest):
    sender_host: str


def json_reply(status: int, payload: BaseModel) -> RouteAnswer:
    return status, payload.model_dump_json().encode(), JSON_MEDIA


def error_reply(status: int, message: str) -> RouteAnswer:
    return status, PeerErrorReply(error=message).model_dump_json().encode(), JSON_MEDIA


def validate_peer_reply(action: HostScheduleAction, raw: bytes, *, node: str) -> bytes:
    """Validate one remote reply against the action's owner model; returns the original bytes."""
    match action:
        case "list":
            _ = HostSchedulesSnapshot.model_validate_json(raw)
        case "get" | "start" | "stop" | "run_now":
            entry = HostScheduleEntry.model_validate_json(raw)
            if entry.host != node:
                raise ValueError("Schedule reply names another host")
        case "delete":
            _ = ScheduleDeleteReply.model_validate_json(raw)
        case "runs":
            _ = _RUNS_ADAPTER.validate_json(raw)
        case "logs":
            _ = ScheduleLogsView.model_validate_json(raw)
    return raw


def dump_runs_json(runs: tuple[ScheduleRunView, ...]) -> bytes:
    return _RUNS_ADAPTER.dump_json(runs)


def creator_uuid_of(row: ScheduleRow) -> str | None:
    """The UUID of the Agent or `/mcp` caller that created the schedule; else None."""
    kind, _, uuid = (row.created_by or "").partition(":")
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
    scope_alias: int | None,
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
    trigger = row.trigger
    return HostScheduleEntry(
        schedule_key=schedule_key(host, scope, row.id, scope_agent),
        host=host,
        scope=scope,
        scope_agent=scope_agent,
        id=row.id,
        name=row.name,
        description=row.description,
        action=row.action,
        enabled=row.enabled,
        status=status,
        last_error=paused if paused is not None and row.enabled else row.last_error,
        created_at=row.created_at,
        updated_at=row.updated_at,
        scope_alias=scope_alias,
        created_by_agent_uuid=creator_uuid_of(row),
        created_by_alias=creator_alias,
        trigger_kind=trigger.kind,
        run_at=trigger.run_at,
        cron_expr=trigger.cron_expr,
        interval_seconds=trigger.interval_seconds,
        timezone=trigger.timezone,
        timeout_seconds=row.timeout_seconds,
        next_launch_at=row.next_fire_at,
    )


# meiva:note
# A script run in the shape `meiva schedules runs` lists. The id is stable for a slot, derived
# from the schedule id and the nominal instant.
def run_view_of(run: RunRow) -> ScheduleRunView:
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
