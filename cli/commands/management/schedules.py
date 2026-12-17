# meiva:note
# `meiva schedules` is a thin client of the Node gateway's /api/schedules surface
# (services/agent_runner/browser_http/schedules.py). Every schedule is addressed by the key the
# listing prints, `host:scope:scope_agent:id`, which is the Node's own `schedule_key`; the gateway
# forwards each verb to the host that owns the schedule. Creating or editing a schedule is the
# host's declarative definition, not a verb here.

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.web.schedules import (
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleLogsView,
    ScheduleRunView,
)
from base.host.boundary.options import options
from cli.commands.agents.node_client import open_node_gateway

_ERROR_CELL = 160
_SCHEDULES = "/api/schedules"
_RUNS = TypeAdapter(tuple[ScheduleRunView, ...])
_ERROR = TypeAdapter(dict[str, object])

# meiva:note
# `status` is the host's launch/exit bookkeeping, never a liveness answer: a runner that dies inside
# a live session records the death in `last_error` and leaves `status` alone, so `running` with an
# error beside it is the designed shape of "the process died". The two lines are printed adjacent
# and the status line says what it is, because 2026-11-04 an operator read `running` and a
# scheduled job that had already died went unattended (task #6163).
_STATUS_NOTE = "launch/exit record, not a liveness check"

type _Control = Literal["start", "stop", "run-now", "delete"]
type _Verb = Literal["ls", "get", "start", "stop", "run-now", "delete", "runs", "logs"]


class _RefusedError(Exception):
    pass


# meiva:note
# Parse the `host:scope:scope_agent:id` key the listing prints. The host is split off last, so a
# host name is never cut by the three fields that follow it.
def schedule_target(key: str) -> HostScheduleTarget:
    parts = key.rsplit(":", 3)
    if len(parts) != 4 or not parts[3].isdecimal():
        raise ValueError(f"schedule key {key!r} is not host:scope:scope_agent:id")
    host, scope, agent, schedule_id = parts
    match scope:
        case "machine" | "local_agent" | "external":
            return HostScheduleTarget(
                host=host,
                scope=scope,
                id=int(schedule_id),
                scope_agent=UUID(agent) if agent else None,
            )
        case _:
            raise ValueError(f"schedule key {key!r} names an unknown scope {scope!r}")


def schedule_key(target: HostScheduleTarget) -> str:
    agent = "" if target.scope_agent is None else str(target.scope_agent)
    return f"{target.host}:{target.scope}:{agent}:{target.id}"


def _params(target: HostScheduleTarget, **extra: int) -> dict[str, str | int]:
    params: dict[str, str | int] = {"host": target.host, "scope": target.scope, "id": target.id}
    if target.scope_agent is not None:
        params["scope_agent"] = str(target.scope_agent)
    return {**params, **extra}


def _checked(resp: httpx.Response) -> httpx.Response:
    if resp.status_code < 400:
        return resp
    try:
        body = _ERROR.validate_json(resp.content)
    except ValidationError:
        body = {}
    reason = body.get("error", body.get("detail"))
    suffix = f" ({reason})" if reason else ""
    raise _RefusedError(f"Node gateway returned HTTP {resp.status_code}{suffix}")


def _trigger(entry: HostScheduleEntry) -> str:
    match entry.trigger_kind:
        case "cron":
            detail = entry.cron_expr
        case "every":
            detail = f"{entry.interval_seconds}s"
        case "at":
            detail = None if entry.run_at is None else entry.run_at.isoformat()
    return f"{entry.trigger_kind} {detail} ({entry.timezone})"


def print_schedule(entry: HostScheduleEntry) -> None:
    print(f"  key:         {entry.schedule_key}")
    print(f"  name:        {entry.name}")
    if entry.description:
        print(f"  description: {entry.description}")
    print(f"  command:     {entry.command}")
    print(f"  enabled:     {entry.enabled}")
    print(f"  status:      {entry.status}  ({_STATUS_NOTE})")
    if entry.last_error:
        print(f"  last_error:  {entry.last_error.splitlines()[-1]}")
    print(f"  trigger:     {_trigger(entry)}")
    if entry.next_launch_at:
        print(f"  next:        {entry.next_launch_at.isoformat()}")
    print(f"  machine:     {entry.machine}")
    if entry.plugin_name:
        print(f"  plugin:      {entry.plugin_name}")
    placement = entry.placement_status
    if entry.placement_reason:
        placement += f" ({entry.placement_reason})"
    print(f"  placement:   {placement}")


# The last line of an error (a traceback's exception line), bounded for one table cell.
def _error_line(error: str | None) -> str:
    if not error:
        return "-"
    line = error.strip().splitlines()[-1] if error.strip() else error
    return line if len(line) <= _ERROR_CELL else line[: _ERROR_CELL - 1] + "…"


def _ls(client: httpx.Client) -> None:
    snapshot = HostSchedulesSnapshot.model_validate_json(_checked(client.get(_SCHEDULES)).content)
    print("key\tname\tenabled\tstatus\tnext\tlast_error")
    for entry in snapshot.schedules:
        nxt = "-" if entry.next_launch_at is None else entry.next_launch_at.isoformat()
        error = _error_line(entry.last_error)
        print(entry.schedule_key, entry.name, entry.enabled, entry.status, nxt, error, sep="\t")
    if snapshot.unavailable_nodes:
        unreachable = ", ".join(snapshot.unavailable_nodes)
        print(f"meiva schedules: not listed, unreachable: {unreachable}", file=sys.stderr)
    for issue in snapshot.unavailable_scopes:
        scope = (
            issue.scope
            if issue.scope_agent is None
            else f"agent {issue.agent_id or issue.scope_agent}"
        )
        print(f"meiva schedules: {issue.host} {scope} not listed: {issue.reason}", file=sys.stderr)


def _get(client: httpx.Client, target: HostScheduleTarget) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/item", params=_params(target)))
    print_schedule(HostScheduleEntry.model_validate_json(resp.content))


def _control(client: httpx.Client, target: HostScheduleTarget, verb: _Control) -> None:
    resp = _checked(client.post(f"{_SCHEDULES}/{verb}", json=target.model_dump(mode="json")))
    if verb == "delete":
        print(f"deleted {schedule_key(target)}")
        return
    print_schedule(HostScheduleEntry.model_validate_json(resp.content))


def _runs(client: httpx.Client, target: HostScheduleTarget, limit: int) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/runs", params=_params(target, limit=limit)))
    print("ran_at\tok\tagent\tnote")
    for run in _RUNS.validate_json(resp.content):
        ok = "-" if run.ok is None else str(run.ok)
        agent = "-" if run.agent_id is None else str(run.agent_id)
        print(run.ran_at.isoformat(), ok, agent, run.note or "", sep="\t")


def _logs(client: httpx.Client, target: HostScheduleTarget, lines: int) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/logs", params=_params(target, lines=lines)))
    view = ScheduleLogsView.model_validate_json(resp.content)
    print(f"source: {view.source}")
    for line in view.lines:
        print(line)


@dataclass(frozen=True)
class _Connection:
    node_config: Path | None
    node_token_file: Path | None
    schedules_cmd: Literal["ls", "get", "start", "stop", "run-now", "delete", "runs", "logs"]


@dataclass(frozen=True)
class _Keyed:
    key: str


@dataclass(frozen=True)
class _RunsOptions:
    key: str
    limit: int


@dataclass(frozen=True)
class _LogsOptions:
    key: str
    lines: int


def _command(args: argparse.Namespace, verb: _Verb) -> Callable[[httpx.Client], None]:
    match verb:
        case "ls":
            return _ls
        case "get":
            target = schedule_target(options(args, _Keyed).key)
            return lambda client: _get(client, target)
        case "start" | "stop" | "run-now" | "delete":
            target = schedule_target(options(args, _Keyed).key)
            return lambda client: _control(client, target, verb)
        case "runs":
            runs = options(args, _RunsOptions)
            target = schedule_target(runs.key)
            return lambda client: _runs(client, target, runs.limit)
        case "logs":
            logs = options(args, _LogsOptions)
            target = schedule_target(logs.key)
            return lambda client: _logs(client, target, logs.lines)


type NodeGateway = Callable[[Path | None, Path | None], httpx.Client]


def h_schedules(args: argparse.Namespace) -> int:
    return run_schedules(args, open_node_gateway)


# meiva:note
# Run one parsed `meiva schedules` verb against the gateway `gateway` opens from the connection the
# entry bound (`--node-config`, or a discovered local token).
def run_schedules(args: argparse.Namespace, gateway: NodeGateway) -> int:
    connection = options(args, _Connection)
    try:
        command = _command(args, connection.schedules_cmd)
        with gateway(connection.node_config, connection.node_token_file) as client:
            command(client)
    except ValidationError:
        print(
            "meiva schedules: invalid schedule key, Node connection configuration or gateway "
            "response",
            file=sys.stderr,
        )
        return 1
    except httpx.RequestError:
        print("meiva schedules: Node gateway is unreachable", file=sys.stderr)
        return 1
    except (_RefusedError, OSError, ValueError) as exc:
        print(f"meiva schedules: {exc}", file=sys.stderr)
        return 1
    return 0
