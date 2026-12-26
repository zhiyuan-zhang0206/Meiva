# meiva:note
# `meiva schedules` is a thin client of the Node gateway's /api/schedules surface
# (meiva_meta_harness/browser_http/schedules.py). Every schedule is addressed by the key the
# listing prints, the Node's own `schedule_key`; the shared contract owns its format and parse
# (`HostScheduleTarget.from_key`), and the gateway forwards each verb to the host that owns it.
# Creating or editing a schedule is the host's declarative definition, not a verb here.

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import TypeAdapter, ValidationError

from base.host.boundary.options import options
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleLogsView,
    ScheduleRunView,
)
from meiva_meta_harness.cli.commands.agents.node_client import GATEWAY_TIMEOUT_S, open_node_gateway
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection

_ERROR_CELL = 160
_SCHEDULES = "/api/schedules"
_TERMINAL_STATUSES = frozenset({"completed", "cancelled"})
_RUNS = TypeAdapter(tuple[ScheduleRunView, ...])
_ERROR = TypeAdapter(dict[str, object])

# meiva:note
# `status` is the host's launch/exit bookkeeping, never a liveness answer: a runner that dies inside
# a live session records the death in `last_error` and leaves `status` alone, so `running` with an
# error beside it is the designed shape of "the process died". The two lines are printed adjacent
# and the status line says what it is, because a user once read `running` and a
# scheduled job that had already died went unattended.
_STATUS_NOTE = "launch/exit record, not a liveness check"

type _Control = Literal["start", "stop", "run-now", "delete"]
type _Verb = Literal["ls", "get", "start", "stop", "run-now", "delete", "runs", "logs"]


class _RefusedError(Exception):
    pass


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
    raise _RefusedError(f"host returned HTTP {resp.status_code}{suffix}")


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
    print(f"  action:      {entry.action}")
    print(f"  enabled:     {entry.enabled}")
    print(f"  status:      {entry.status}  ({_STATUS_NOTE})")
    if entry.last_error:
        print(f"  last_error:  {entry.last_error.splitlines()[-1]}")
    print(f"  trigger:     {_trigger(entry)}")
    if entry.next_launch_at:
        print(f"  next:        {entry.next_launch_at.isoformat()}")
    print(f"  host:        {entry.host}")


# The last line of an error (a traceback's exception line), bounded for one table cell.
def _error_line(error: str | None) -> str:
    if not error:
        return "-"
    line = error.strip().splitlines()[-1] if error.strip() else error
    return line if len(line) <= _ERROR_CELL else line[: _ERROR_CELL - 1] + "…"


def _owner(entry: HostScheduleEntry) -> str:
    if entry.scope == "machine" or entry.scope_agent is None:
        return "system"
    if entry.scope_alias is not None:
        return f"#{entry.scope_alias}"
    return entry.scope_agent[-8:]


def _ls(client: httpx.Client, *, show_all: bool, as_json: bool) -> None:
    snapshot = HostSchedulesSnapshot.model_validate_json(_checked(client.get(_SCHEDULES)).content)
    schedules = (
        snapshot.schedules
        if show_all
        else tuple(s for s in snapshot.schedules if s.status not in _TERMINAL_STATUSES)
    )
    if as_json:
        print(snapshot.model_copy(update={"schedules": schedules}).model_dump_json(indent=2))
    else:
        print("key\towner\tname\ttrigger\tenabled\tstatus\tnext\tlast_error")
        for entry in schedules:
            nxt = "-" if entry.next_launch_at is None else entry.next_launch_at.isoformat()
            error = _error_line(entry.last_error)
            print(
                entry.schedule_key,
                _owner(entry),
                entry.name,
                _trigger(entry),
                entry.enabled,
                entry.status,
                nxt,
                error,
                sep="\t",
            )
    if snapshot.unavailable_hosts:
        unreachable = ", ".join(snapshot.unavailable_hosts)
        print(f"meiva schedules: not listed, unreachable: {unreachable}", file=sys.stderr)
    for issue in snapshot.unavailable_scopes:
        scope = (
            issue.scope
            if issue.scope_agent is None
            else f"agent {issue.agent_id or issue.scope_agent}"
        )
        print(f"meiva schedules: {issue.host} {scope} not listed: {issue.reason}", file=sys.stderr)


def _get(client: httpx.Client, target: HostScheduleTarget, *, as_json: bool) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/item", params=_params(target)))
    entry = HostScheduleEntry.model_validate_json(resp.content)
    if as_json:
        print(entry.model_dump_json(indent=2))
        return
    print_schedule(entry)


def _control(client: httpx.Client, target: HostScheduleTarget, verb: _Control) -> None:
    resp = _checked(client.post(f"{_SCHEDULES}/{verb}", json=target.model_dump(mode="json")))
    if verb == "delete":
        print(f"deleted {target.key}")
        return
    print_schedule(HostScheduleEntry.model_validate_json(resp.content))


def _runs(client: httpx.Client, target: HostScheduleTarget, limit: int, *, as_json: bool) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/runs", params=_params(target, limit=limit)))
    runs = _RUNS.validate_json(resp.content)
    if as_json:
        print(json.dumps([run.model_dump(mode="json") for run in runs], indent=2))
        return
    print("ran_at\tok\tnote")
    for run in runs:
        ok = "-" if run.ok is None else str(run.ok)
        print(run.ran_at.isoformat(), ok, run.note or "", sep="\t")


def _logs(client: httpx.Client, target: HostScheduleTarget, lines: int, *, as_json: bool) -> None:
    resp = _checked(client.get(f"{_SCHEDULES}/logs", params=_params(target, lines=lines)))
    view = ScheduleLogsView.model_validate_json(resp.content)
    if as_json:
        print(view.model_dump_json(indent=2))
        return
    print(f"source: {view.source}")
    for line in view.lines:
        print(line)


@dataclass(frozen=True)
class _Connection:
    node_connection: LocalHostConnection
    schedules_cmd: Literal["ls", "get", "start", "stop", "run-now", "delete", "runs", "logs"]


@dataclass(frozen=True)
class _LsOptions:
    all: bool
    json: bool


@dataclass(frozen=True)
class _Keyed:
    key: str


@dataclass(frozen=True)
class _KeyedJson:
    key: str
    json: bool


@dataclass(frozen=True)
class _RunsOptions:
    key: str
    limit: int
    json: bool


@dataclass(frozen=True)
class _LogsOptions:
    key: str
    lines: int
    json: bool


def _command(args: argparse.Namespace, verb: _Verb) -> Callable[[httpx.Client], None]:
    match verb:
        case "ls":
            ls_opts = options(args, _LsOptions)
            return lambda client: _ls(client, show_all=ls_opts.all, as_json=ls_opts.json)
        case "get":
            get_opts = options(args, _KeyedJson)
            target = HostScheduleTarget.from_key(get_opts.key)
            return lambda client: _get(client, target, as_json=get_opts.json)
        case "start" | "stop" | "run-now" | "delete":
            target = HostScheduleTarget.from_key(options(args, _Keyed).key)
            return lambda client: _control(client, target, verb)
        case "runs":
            runs = options(args, _RunsOptions)
            target = HostScheduleTarget.from_key(runs.key)
            return lambda client: _runs(client, target, runs.limit, as_json=runs.json)
        case "logs":
            logs = options(args, _LogsOptions)
            target = HostScheduleTarget.from_key(logs.key)
            return lambda client: _logs(client, target, logs.lines, as_json=logs.json)


type NodeGateway = Callable[[LocalHostConnection], httpx.Client]


def h_schedules(args: argparse.Namespace) -> int:
    return run_schedules(args, open_node_gateway)


# meiva:note
# Run one parsed `meiva schedules` verb against the gateway `gateway` opens from the connection the
# entry bound (the discovered local token).
def run_schedules(args: argparse.Namespace, gateway: NodeGateway) -> int:
    connection = options(args, _Connection)
    try:
        command = _command(args, connection.schedules_cmd)
        with gateway(connection.node_connection) as client:
            command(client)
    except ValidationError:
        print(
            "meiva schedules: invalid schedule key, host configuration or response",
            file=sys.stderr,
        )
        return 1
    except httpx.TimeoutException:
        print(
            f"meiva schedules: host did not answer in time ({GATEWAY_TIMEOUT_S:g} s)",
            file=sys.stderr,
        )
        return 1
    except httpx.RequestError:
        print("meiva schedules: host is unreachable", file=sys.stderr)
        return 1
    except (_RefusedError, OSError, ValueError) as exc:
        print(f"meiva schedules: {exc}", file=sys.stderr)
        return 1
    return 0
