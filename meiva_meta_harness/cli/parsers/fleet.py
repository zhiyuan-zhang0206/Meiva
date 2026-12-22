"""`meiva fleet status` parser (settings-free)."""

from __future__ import annotations

import argparse


def _add_hosts_and_json(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument(
        "--hosts",
        action="append",
        default=None,
        help="target host name(s), comma-separated or repeatable (defaults to all hosts in host.json)",
    )
    _ = parser.add_argument("--json", action="store_true", dest="as_json", default=False)


def _h_fleet_status(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.fleet import cmd_fleet_status
    from meiva_meta_harness.cli.database.runtime import runtime_of

    hosts: list[str] | None = getattr(args, "hosts", None)
    return cmd_fleet_status(
        runtime_of(args),
        hosts=hosts,
        as_json=bool(getattr(args, "as_json", False)),
    )


def add_fleet_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    fleet_p = sub.add_parser(
        "fleet",
        help="inspect fleet hosts over meiva-root HTTP (no SSH)",
    )
    fleet_sub = fleet_p.add_subparsers(dest="fleet_cmd", required=True)

    status_p = fleet_sub.add_parser(
        "status",
        help="query GET /root/v1/status across target hosts concurrently",
    )
    _add_hosts_and_json(status_p)
    status_p.set_defaults(func=_h_fleet_status)
