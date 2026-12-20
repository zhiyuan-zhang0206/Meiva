from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from base.host.env.lifecycle import child_environment, spawn_logged
from base.host.env.process_lifecycle import ProcessKind
from base.paths.home import user_home as resolve_user_home
from meiva_meta_harness.fleet.ops.deploy import default_runner, deploy_fleet, load_fleet_config


def _register_fleet_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    user_home: Path,
    default_repo: Path,
) -> None:
    fleet = subparsers.add_parser(
        "fleet", help="Deploy one unified release across configured fleet hosts (peer transport)."
    )
    _ = fleet.add_argument(
        "--config",
        type=Path,
        default=user_home / ".meiva" / "fleet-deploy.json",
    )
    _ = fleet.add_argument("--repo", type=Path, default=default_repo)
    _ = fleet.add_argument("--ref", default="origin/main")
    _ = fleet.add_argument("--targets", default=None)
    _ = fleet.add_argument(
        "--controller-home",
        type=Path,
        default=None,
        help="Controller host home providing host.json/deploy-artifacts for peer deploy.",
    )
    _ = fleet.add_argument("--dry-run", action="store_true", default=False)
    # Set on the detached child that runs the rollout; see `_detach_fleet`.
    _ = fleet.add_argument("--in-session", action="store_true", help=argparse.SUPPRESS)
    _ = fleet.add_argument(
        "--force-rebuild",
        action="store_true",
        default=False,
        help="Rebuild web on every target even when its build inputs are unchanged.",
    )


class _FleetArgs(argparse.Namespace):
    config: Path | None
    controller_home: Path | None
    dry_run: bool
    force_rebuild: bool
    in_session: bool
    ref: str
    repo: Path
    targets: str | None


def _parse_targets_arg(raw: str | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    parts = [item.strip() for item in raw.split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError(f"Invalid --targets list: {raw!r}")
    return tuple(parts)


def _detach_fleet(argv: Sequence[str], log_dir: Path) -> int:
    """Run the update in its own session and relay its log until it ends.

    The controller's own host restarts mid-update; a user shell living under that host is
    killed with it, while a process in its own session keeps going and leaves its whole output
    in the log.
    """
    log_path = log_dir / f"fleet-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.log"
    kind = ProcessKind.DEPLOY_DETACHED
    child = spawn_logged(
        kind,
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "meiva_meta_harness.fleet.ops.cli",
            *argv,
            "--in-session",
        ],
        log_path,
        env=child_environment(kind),
    )
    _ = sys.stderr.write(
        f"fleet update runs in its own session (pid {child.pid}); log: {log_path}\n"
    )
    with log_path.open("rb") as relay:
        while True:
            returncode = child.poll()
            if chunk := relay.read():
                _ = sys.stdout.buffer.write(chunk)
                _ = sys.stdout.flush()
            if returncode is not None:
                return returncode
            time.sleep(0.5)


def _run_fleet_command(args: _FleetArgs, *, argv: Sequence[str]) -> int:
    if args.config is None:
        raise ValueError("--config is required")
    cfg = load_fleet_config(args.config)
    if not args.dry_run and not args.in_session:
        home = args.controller_home or (
            None if cfg.controller_home is None else Path(cfg.controller_home)
        )
        if home is None:
            raise ValueError("a fleet update needs --controller-home or controller_home")
        return _detach_fleet(argv, home / "state" / "deploy-runs")
    result = deploy_fleet(
        cfg,
        repo_path=args.repo,
        ref=args.ref,
        target_names=_parse_targets_arg(args.targets),
        dry_run=args.dry_run,
        controller_home=args.controller_home,
        runner=default_runner,
        monotonic=time.monotonic,
        sleep=time.sleep,
        force_rebuild=args.force_rebuild,
    )
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    return 0 if result.ok else 1


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Deploy a release across the Fleet.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _register_fleet_command(subparsers, resolve_user_home().resolve(), Path.cwd())
    args = _FleetArgs()
    _ = parser.parse_args(list(argv), namespace=args)
    return _run_fleet_command(args, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
