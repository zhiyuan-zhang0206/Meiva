from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.options import options
from meiva_meta_harness.cli.parsers import parse_args
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection

_CONNECTION = LocalHostConnection(Path("meiva.token"), 8280)


@dataclass(frozen=True)
class _LsParsed:
    schedules_cmd: str
    all: bool
    json: bool


@dataclass(frozen=True)
class _KeyedJsonParsed:
    schedules_cmd: str
    key: str
    json: bool


@dataclass(frozen=True)
class _RunsParsed:
    schedules_cmd: str
    key: str
    limit: int
    json: bool


@dataclass(frozen=True)
class _LogsParsed:
    schedules_cmd: str
    key: str
    lines: int
    json: bool


def test_schedules_parser_supports_all_and_json_flags() -> None:
    ls_default = options(parse_args(["schedules", "ls"], node_connection=_CONNECTION), _LsParsed)
    assert ls_default == _LsParsed(schedules_cmd="ls", all=False, json=False)

    ls_full = options(
        parse_args(["schedules", "ls", "--all", "--json"], node_connection=_CONNECTION), _LsParsed
    )
    assert ls_full == _LsParsed(schedules_cmd="ls", all=True, json=True)

    get_json = options(
        parse_args(["schedules", "get", "h:machine::1", "--json"], node_connection=_CONNECTION),
        _KeyedJsonParsed,
    )
    assert get_json == _KeyedJsonParsed(schedules_cmd="get", key="h:machine::1", json=True)

    runs_json = options(
        parse_args(
            ["schedules", "runs", "h:machine::1", "--limit", "10", "--json"],
            node_connection=_CONNECTION,
        ),
        _RunsParsed,
    )
    assert runs_json == _RunsParsed(schedules_cmd="runs", key="h:machine::1", limit=10, json=True)

    logs_json = options(
        parse_args(
            ["schedules", "logs", "h:machine::1", "--lines", "40", "--json"],
            node_connection=_CONNECTION,
        ),
        _LogsParsed,
    )
    assert logs_json == _LogsParsed(schedules_cmd="logs", key="h:machine::1", lines=40, json=True)
