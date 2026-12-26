"""`meiva schedules` — the host's schedule verbs.

Every verb but `ls` takes the `host:scope:scope_agent:id` key that `ls` prints. The handler
lazy-imports its implementation so parser building never loads Settings (see ``meiva_meta_harness.cli.main`` module
docstring); the Node connection is bound the same way as `meiva agents`
(``meiva_meta_harness.cli.commands.agents.parsers.node_connection``)."""

from __future__ import annotations

import argparse


def _h_schedules(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.management.schedules import h_schedules

    return h_schedules(args)


def add_schedules_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    schedules_p = sub.add_parser(
        "schedules",
        help="read and control host schedules "
        "(ls / get / start / stop / run-now / delete / runs / logs)",
        allow_abbrev=False,
    )
    schedules_sub = schedules_p.add_subparsers(dest="schedules_cmd", required=True)

    ls_p = schedules_sub.add_parser("ls", help="list every host's schedules with their keys")
    ls_p.add_argument(
        "--all", action="store_true", help="include completed and cancelled schedules"
    )
    ls_p.add_argument("--json", action="store_true", help="print the schedule snapshot as JSON")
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
        if verb == "get":
            verb_p.add_argument("--json", action="store_true", help="print the schedule as JSON")
        verb_p.set_defaults(func=_h_schedules)

    runs_p = schedules_sub.add_parser("runs", help="run history, newest first")
    runs_p.add_argument("key", help="schedule key from `meiva schedules ls`")
    # Presentation bound — the run-history
    # window; larger values only widen the output.
    runs_p.add_argument("--limit", type=int, default=50, help="rows to show, 1..200 (default 50)")
    runs_p.add_argument("--json", action="store_true", help="print run history as JSON")
    runs_p.set_defaults(func=_h_schedules)

    logs_p = schedules_sub.add_parser("logs", help="the tail of the latest run's log")
    logs_p.add_argument("key", help="schedule key from `meiva schedules ls`")
    # Presentation bound — the capture window
    # for a human reader; larger values only widen the output.
    logs_p.add_argument(
        "--lines", type=int, default=200, help="lines to capture, 1..2000 (default 200)"
    )
    logs_p.add_argument("--json", action="store_true", help="print logs as JSON")
    logs_p.set_defaults(func=_h_schedules)
