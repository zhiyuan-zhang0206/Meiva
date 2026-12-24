"""`meiva schedules` — the host's schedule verbs.

`create` registers a script on this machine. Every other verb but `ls` takes the `host:scope:scope_agent:id` key that `ls` prints. The handler
lazy-imports its implementation so parser building never loads Settings (see ``meiva_meta_harness.cli.main`` module
docstring); the Node connection is bound the same way as `meiva agents`
(``meiva_meta_harness.cli.commands.agents.parsers.node_connection``)."""

from __future__ import annotations

import argparse
from pathlib import Path


def _h_schedules(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.management.schedules import h_schedules

    return h_schedules(args)


def _h_create(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.management.schedules import h_create

    return h_create(args)


def _add_create_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    create_p = sub.add_parser("create", help="run a Python script on this machine on a schedule")
    create_p.add_argument("script", type=Path, help="the script; the host keeps a copy of its text")
    create_p.add_argument("--name", required=True)
    create_p.add_argument("--description")
    trigger = create_p.add_mutually_exclusive_group(required=True)
    trigger.add_argument("--every", type=int, metavar="SECONDS", help="fixed interval, 30 or more")
    trigger.add_argument("--cron", metavar="EXPR", help="five-field cron expression")
    trigger.add_argument("--at", metavar="TIME", help="once, at an ISO 8601 time with a UTC offset")
    create_p.add_argument(
        "--timezone", help="IANA zone the cron expression is read in (default: this machine's)"
    )
    create_p.add_argument(
        "--timeout", type=int, metavar="SECONDS", help="end a run after this long (default 600)"
    )
    create_p.add_argument(
        "--host-config",
        type=Path,
        help="local Agent Host host.json, for its loopback port and credential",
    )
    create_p.set_defaults(func=_h_create)


def add_schedules_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    schedules_p = sub.add_parser(
        "schedules",
        help="create, read and control host schedules "
        "(create / ls / get / start / stop / run-now / delete / runs / logs)",
        allow_abbrev=False,
    )
    schedules_sub = schedules_p.add_subparsers(dest="schedules_cmd", required=True)

    _add_create_parser(schedules_sub)
    ls_p = schedules_sub.add_parser("ls", help="list every host's schedules with their keys")
    ls_p.set_defaults(func=_h_schedules)
    for verb, helptext in (
        ("get", "show one schedule"),
        ("start", "enable the next fire"),
        ("stop", "disable future fires"),
        ("run-now", "make one fire immediately eligible"),
        ("delete", "delete an external schedule"),
    ):
        verb_p = schedules_sub.add_parser(verb, help=helptext)
        verb_p.add_argument("key", help="schedule key from `meiva schedules ls`")
        verb_p.set_defaults(func=_h_schedules)

    runs_p = schedules_sub.add_parser("runs", help="run history, newest first")
    runs_p.add_argument("key", help="schedule key from `meiva schedules ls`")
    # Presentation bound — the run-history
    # window; larger values only widen the output.
    runs_p.add_argument("--limit", type=int, default=50, help="rows to show, 1..200 (default 50)")
    runs_p.set_defaults(func=_h_schedules)

    logs_p = schedules_sub.add_parser("logs", help="the tail of the latest run's log")
    logs_p.add_argument("key", help="schedule key from `meiva schedules ls`")
    # Presentation bound — the capture window
    # for a human reader; larger values only widen the output.
    logs_p.add_argument(
        "--lines", type=int, default=200, help="lines to capture, 1..2000 (default 200)"
    )
    logs_p.set_defaults(func=_h_schedules)
