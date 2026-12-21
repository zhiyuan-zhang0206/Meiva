"""`meiva fleet status|stop|start|update` parser (settings-free)."""

from __future__ import annotations

import argparse
import math
from pathlib import Path


def _positive_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"timeout must be a positive number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(f"timeout must be finite and > 0: {raw!r}")
    return value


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


def _h_fleet_stop(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.fleet import cmd_fleet_stop
    from meiva_meta_harness.cli.database.runtime import runtime_of

    hosts: list[str] | None = getattr(args, "hosts", None)
    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_fleet_stop(
        runtime_of(args),
        hosts=hosts,
        force=bool(getattr(args, "force", False)),
        timeout_s=timeout_s,
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_fleet_start(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.fleet import cmd_fleet_start
    from meiva_meta_harness.cli.database.runtime import runtime_of

    hosts: list[str] | None = getattr(args, "hosts", None)
    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_fleet_start(
        runtime_of(args),
        hosts=hosts,
        timeout_s=timeout_s,
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_fleet_update(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.fleet import cmd_fleet_update
    from meiva_meta_harness.cli.database.runtime import runtime_of

    hosts: list[str] | None = getattr(args, "hosts", None)
    repo: Path | None = getattr(args, "repo", None)
    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_fleet_update(
        runtime_of(args),
        repo=repo,
        ref=str(getattr(args, "ref", "HEAD")),
        hosts=hosts,
        stage_only=bool(getattr(args, "stage_only", False)),
        stop_first=bool(getattr(args, "stop_first", False)),
        force=bool(getattr(args, "force", False)),
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        no_prune=bool(getattr(args, "no_prune", False)),
        timeout_s=timeout_s,
        as_json=bool(getattr(args, "as_json", False)),
    )


def add_fleet_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    fleet_p = sub.add_parser(
        "fleet",
        help="inspect, stop, start, or update fleet hosts over meiva-root HTTP (no SSH)",
    )
    fleet_sub = fleet_p.add_subparsers(dest="fleet_cmd", required=True)

    status_p = fleet_sub.add_parser(
        "status",
        help="query GET /root/v1/status across target hosts concurrently",
    )
    _add_hosts_and_json(status_p)
    status_p.set_defaults(func=_h_fleet_status)

    stop_p = fleet_sub.add_parser(
        "stop",
        help="stop target hosts via meiva-root (remote hosts first, local host last)",
    )
    _add_hosts_and_json(stop_p)
    _ = stop_p.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="skip HTTP quiesce drain before stopping units",
    )
    _ = stop_p.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="drain timeout in seconds before stopping units (default: 120s)",
    )
    _ = stop_p.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="leave external bridge units running",
    )
    stop_p.set_defaults(func=_h_fleet_stop)

    start_p = fleet_sub.add_parser(
        "start",
        help="start target hosts concurrently via meiva-root",
    )
    _add_hosts_and_json(start_p)
    _ = start_p.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="health probe timeout in seconds (default: 180s host, 30s web)",
    )
    _ = start_p.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="leave external bridge units stopped",
    )
    start_p.set_defaults(func=_h_fleet_start)

    update_p = fleet_sub.add_parser(
        "update",
        help="pack one commit, stage on all targets fail-closed, then activate remotes before local",
    )
    _add_hosts_and_json(update_p)
    _ = update_p.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="git repository path to archive (defaults to the running checkout)",
    )
    _ = update_p.add_argument(
        "--ref",
        default="HEAD",
        help="git ref or commit to deploy (default: HEAD)",
    )
    _ = update_p.add_argument(
        "--stage-only",
        action="store_true",
        default=False,
        help="upload and stage the release on all targets without activating",
    )
    _ = update_p.add_argument(
        "--stop-first",
        action="store_true",
        default=False,
        help="stop all target hosts before activating the staged release",
    )
    _ = update_p.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="skip HTTP quiesce drain during stop/activation",
    )
    _ = update_p.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="skip staging and reloading external bridge units",
    )
    _ = update_p.add_argument(
        "--no-prune",
        action="store_true",
        default=False,
        help="skip pruning superseded host and bridge releases after activation",
    )
    _ = update_p.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="health probe timeout in seconds after activation",
    )
    update_p.set_defaults(func=_h_fleet_update)
