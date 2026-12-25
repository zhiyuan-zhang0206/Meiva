"""`meiva start|stop|update` parsers (settings-free)."""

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


def _targets(args: argparse.Namespace) -> tuple[list[str] | None, bool]:
    hosts: list[str] | None = getattr(args, "hosts", None)
    return hosts, bool(getattr(args, "all_hosts", False))


def _add_target_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    _ = group.add_argument(
        "--hosts",
        action="append",
        default=None,
        help="target host name(s) from host.json, comma-separated or repeatable (default: this host)",
    )
    _ = group.add_argument(
        "--all",
        action="store_true",
        dest="all_hosts",
        default=False,
        help="target every host in host.json",
    )


def _h_start(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_start
    from meiva_meta_harness.cli.database.runtime import runtime_of

    timeout_s: float | None = getattr(args, "timeout_s", None)
    hosts, all_hosts = _targets(args)
    return cmd_host_start(
        runtime_of(args),
        hosts=hosts,
        all_hosts=all_hosts,
        timeout_s=timeout_s,
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_stop(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_stop
    from meiva_meta_harness.cli.database.runtime import runtime_of

    timeout_s: float | None = getattr(args, "timeout_s", None)
    hosts, all_hosts = _targets(args)
    return cmd_host_stop(
        runtime_of(args),
        hosts=hosts,
        all_hosts=all_hosts,
        timeout_s=timeout_s,
        force=bool(getattr(args, "force", False)),
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_update(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_update
    from meiva_meta_harness.cli.database.runtime import runtime_of

    timeout_s: float | None = getattr(args, "timeout_s", None)
    hosts, all_hosts = _targets(args)
    raw_repo: Path | None = getattr(args, "repo", None)
    required: dict[str, object] = vars(args)
    return cmd_host_update(
        runtime_of(args),
        hosts=hosts,
        all_hosts=all_hosts,
        repo=raw_repo,
        ref=str(required["ref"]),
        stage_only=bool(getattr(args, "stage_only", False)),
        activate_only=bool(getattr(args, "activate_only", False)),
        force=bool(getattr(args, "force", False)),
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        timeout_s=timeout_s,
        as_json=bool(getattr(args, "as_json", False)),
    )


def add_host_lifecycle_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    start = sub.add_parser(
        "start",
        help="start services via meiva-root and check health",
    )
    _ = start.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="health probe timeout in seconds (default: 180s host, 30s web)",
    )
    _ = start.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="leave external bridge units stopped",
    )
    _ = start.add_argument("--json", action="store_true", dest="as_json", default=False)
    _add_target_flags(start)
    start.set_defaults(func=_h_start)

    stop = sub.add_parser(
        "stop",
        help="stop services via meiva-root while leaving meiva-root running",
    )
    _ = stop.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="drain timeout in seconds before stopping units (default: 120s)",
    )
    _ = stop.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="skip HTTP quiesce drain before stopping units",
    )
    _ = stop.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="leave external bridge units running",
    )
    _ = stop.add_argument("--json", action="store_true", dest="as_json", default=False)
    _add_target_flags(stop)
    stop.set_defaults(func=_h_stop)

    update = sub.add_parser(
        "update",
        help="pack one commit, stage it on every target, then activate remotes before local (no SSH)",
    )
    _ = update.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="git repository path to archive (optional with --activate-only and a full commit SHA or rel-<10hex>)",
    )
    _ = update.add_argument(
        "--ref",
        required=True,
        help="git ref or commit to deploy (without --repo in --activate-only: full 40-char SHA or rel-<10hex>)",
    )
    mode = update.add_mutually_exclusive_group()
    _ = mode.add_argument(
        "--stage-only",
        action="store_true",
        default=False,
        help="upload and stage the release without activating it",
    )
    _ = mode.add_argument(
        "--activate-only",
        action="store_true",
        default=False,
        help="activate a previously staged release without packing or staging",
    )
    _ = update.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="skip HTTP quiesce drain during stop/activation",
    )
    _ = update.add_argument(
        "--skip-bridges",
        action="store_true",
        default=False,
        help="skip staging and reloading external bridge units",
    )
    _ = update.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="health probe timeout in seconds after activation",
    )
    _ = update.add_argument("--json", action="store_true", dest="as_json", default=False)
    _add_target_flags(update)
    update.set_defaults(func=_h_update)
