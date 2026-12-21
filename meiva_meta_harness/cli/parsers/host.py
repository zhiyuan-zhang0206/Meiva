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


def _h_start(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_start
    from meiva_meta_harness.cli.database.runtime import runtime_of

    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_host_start(
        runtime_of(args),
        timeout_s=timeout_s,
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_stop(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_stop
    from meiva_meta_harness.cli.database.runtime import runtime_of

    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_host_stop(
        runtime_of(args),
        timeout_s=timeout_s,
        force=bool(getattr(args, "force", False)),
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )


def _h_update(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_update
    from meiva_meta_harness.cli.database.runtime import runtime_of

    repo: Path | None = getattr(args, "repo", None)
    timeout_s: float | None = getattr(args, "timeout_s", None)
    return cmd_host_update(
        runtime_of(args),
        repo=repo,
        ref=str(getattr(args, "ref", "HEAD")),
        stage_only=bool(getattr(args, "stage_only", False)),
        stop_first=bool(getattr(args, "stop_first", False)),
        force=bool(getattr(args, "force", False)),
        skip_bridges=bool(getattr(args, "skip_bridges", False)),
        no_prune=bool(getattr(args, "no_prune", False)),
        timeout_s=timeout_s,
        as_json=bool(getattr(args, "as_json", False)),
    )


def add_host_lifecycle_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    start = sub.add_parser(
        "start",
        help="start this host's services via meiva-root and check health",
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
    start.set_defaults(func=_h_start)

    stop = sub.add_parser(
        "stop",
        help="stop this host's services via meiva-root while leaving meiva-root running",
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
    stop.set_defaults(func=_h_stop)

    update = sub.add_parser(
        "update",
        help="pack a git commit, stage it on local meiva-root, and activate it (no SSH)",
    )
    _ = update.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="git repository path to archive (defaults to the running checkout)",
    )
    _ = update.add_argument(
        "--ref",
        default="HEAD",
        help="git ref or commit to deploy (default: HEAD)",
    )
    _ = update.add_argument(
        "--stage-only",
        action="store_true",
        default=False,
        help="upload and stage the release without activating it",
    )
    _ = update.add_argument(
        "--stop-first",
        action="store_true",
        default=False,
        help="stop services via meiva-root before activating the staged release",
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
        "--no-prune",
        action="store_true",
        default=False,
        help="skip pruning superseded host and bridge releases after activation",
    )
    _ = update.add_argument(
        "--timeout-s",
        type=_positive_timeout,
        default=None,
        help="health probe timeout in seconds after activation",
    )
    _ = update.add_argument("--json", action="store_true", dest="as_json", default=False)
    update.set_defaults(func=_h_update)
