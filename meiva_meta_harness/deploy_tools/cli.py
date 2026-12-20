from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from base.host.env.lifecycle import child_environment, spawn_logged
from base.host.env.process_lifecycle import ProcessKind
from base.paths.home import user_home as resolve_user_home
from base.paths.host_home import host_home
from meiva_meta_harness.host_deploy import DEFAULT_BROWSER_PORT
from meiva_meta_harness.host_deploy.contracts import resolve_host_config_path
from meiva_meta_harness.host_deploy.node_deploy import (
    finalize_local_token_file,
    migrate_local_token_file,
)

from .contracts import DeployResult, HostLayout, PruneResult
from .deploy_report import inspect_release
from .fleet import default_runner, deploy_fleet, load_fleet_config
from .fs_ops import read_symlink_target
from .harness_deploy import install_harness
from .node_deploy import NodeDeployer, activate_prepared_release, build_default_deployer
from .plist import run_host_preflight


def _emit_deploy_result(res: DeployResult) -> None:
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")


def _emit_prune_result(res: PruneResult) -> None:
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")


def _add_host_flags(sub: argparse.ArgumentParser, default_home: Path) -> None:
    _ = sub.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
    _ = sub.add_argument("--config", type=Path, default=None)
    _ = sub.add_argument("--user-home", type=Path, default=None)
    _ = sub.add_argument("--port", type=int, default=None)
    _ = sub.add_argument("--browser-port", type=int, default=DEFAULT_BROWSER_PORT)
    _ = sub.add_argument("--label", default=None)
    _ = sub.add_argument("--node", dest="node_name", default=None)


def _register_host_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    host_parser = subparsers.add_parser("host", help="Stage or activate agent-host.")
    host_sub = host_parser.add_subparsers(dest="subcommand", required=True)

    stage = host_sub.add_parser("stage")
    _add_host_flags(stage, default_home)
    _ = stage.add_argument("--source", type=Path, required=True)
    _ = stage.add_argument("--release", default=None)
    _ = stage.add_argument("--sha", default=None)

    activate = host_sub.add_parser("activate")
    _add_host_flags(activate, default_home)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--drain-timeout-s", type=float, default=120.0)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--force", action="store_true")
    _ = activate.add_argument("--detached", action="store_true")

    token_file = host_sub.add_parser(
        "token-file",
        help="Migrate the host-local token file to its current name, or finalize the rename.",
    )
    _ = token_file.add_argument("action", choices=("migrate", "finalize"))
    _ = token_file.add_argument(
        "--home", "--host-home", dest="home", type=Path, default=default_home
    )
    _ = token_file.add_argument("--config", type=Path, default=None)

    preflight = host_sub.add_parser(
        "preflight",
        help="Derive and validate the host plist inside the staged release during prepare.",
    )
    _ = preflight.add_argument(
        "--home", "--host-home", dest="home", type=Path, default=default_home
    )
    _ = preflight.add_argument("--out", type=Path, required=True)

    prune = host_sub.add_parser("prune")
    _add_host_flags(prune, default_home)
    _ = prune.add_argument("--keep", type=int, default=5)
    mode = prune.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true", default=False)
    _ = mode.add_argument("--dry-run", action="store_false", dest="apply")


def _register_status(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    status = subparsers.add_parser("status", help="Inspect unified host layout.")
    _ = status.add_argument("--host-home", "--home", dest="home", type=Path, default=default_home)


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


def _register_inspect_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser], default_home: Path
) -> None:
    inspect = subparsers.add_parser(
        "inspect", help="Show the per-stage timing breakdown recorded for a release."
    )
    _ = inspect.add_argument("release_id")
    _ = inspect.add_argument("--host-home", "--home", dest="home", type=Path, default=default_home)
    _ = inspect.add_argument("--json", action="store_true", dest="as_json", default=False)


class _CliArgs(argparse.Namespace):
    command: str
    subcommand: str
    home: Path
    config: Path | None
    user_home: Path | None
    launch_agents_dir: Path | None
    port: int | None
    browser_port: int | None
    label: str | None
    node_name: str | None
    source: Path
    release: str | None
    sha: str | None
    harness_sha: str
    drain_timeout_s: float
    health_timeout_s: float
    force: bool
    detached: bool
    keep: int
    apply: bool
    action: str
    repo: Path
    ref: str
    targets: str | None
    controller_home: Path | None
    dry_run: bool
    in_session: bool
    force_rebuild: bool
    release_id: str
    as_json: bool
    out: Path


def _run_token_file_command(args: _CliArgs) -> int:
    home = args.home.resolve()
    config = resolve_host_config_path(home) if args.config is None else args.config.resolve()
    step = (migrate_local_token_file if args.action == "migrate" else finalize_local_token_file)(
        home, config
    )
    _ = sys.stdout.write(json.dumps(asdict(step), indent=2) + "\n")
    return 0


def _run_host_command(args: _CliArgs, user_home: Path, argv: Sequence[str]) -> int:
    if args.subcommand == "token-file":
        return _run_token_file_command(args)
    if args.subcommand == "preflight":
        try:
            report = run_host_preflight(args.home, args.out, user_home=user_home, uid=os.geteuid())
        except (ValueError, RuntimeError) as exc:
            # Prepare reports the last line as its failure.
            _ = sys.stderr.write(f"{exc}\n")
            return 1
        _ = sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0
    deployer = build_default_deployer(
        home=args.home,
        config=args.config,
        user_home=user_home if args.user_home is None else args.user_home,
        port=18281 if args.port is None else args.port,
        browser_port=args.browser_port,
        label=args.label,
        node_name=args.node_name,
    )
    if args.subcommand == "prune":
        _emit_prune_result(deployer.prune(keep=args.keep, dry_run=not args.apply))
        return 0
    if args.subcommand == "stage":
        res = deployer.stage(
            args.source,
            release_id=args.release,
            sha=args.sha,
        )
    else:
        return _switch_host_release(args, deployer, argv)
    _emit_deploy_result(res)
    return 0


def _switch_host_release(args: _CliArgs, deployer: NodeDeployer, argv: Sequence[str]) -> int:
    if args.release is None:
        raise ValueError("--release is required")
    release_id = args.release

    detached_command = None
    if args.detached:
        detached_command = [
            str(deployer.releases_dir / release_id / ".venv/bin/python"),
            "-I",
            "-B",
            "-m",
            "meiva_meta_harness.deploy_tools",
            *(arg for arg in argv if arg != "--detached"),
        ]
    result = activate_prepared_release(
        deployer,
        release_id,
        drain_timeout_s=args.drain_timeout_s,
        health_timeout_s=args.health_timeout_s,
        force=args.force,
        detached_command=detached_command,
        port=args.port,
    )
    if result is None:
        result = deployer.activate(
            release_id,
            drain_timeout_s=args.drain_timeout_s,
            health_timeout_s=args.health_timeout_s,
            force=args.force,
            detached=args.detached,
        )
    _emit_deploy_result(result)
    return int(result.status == "failed")


def _run_status_command(host_home: Path) -> int:
    layout = HostLayout(host_home.resolve())
    releases = (
        sorted(p.name for p in layout.releases_dir.iterdir() if p.is_dir())
        if layout.releases_dir.is_dir()
        else []
    )
    pools = layout.host_home / "shared"
    payload = {
        "host_home": str(layout.host_home),
        "node_entry_installed": layout.node_entry_script.is_file(),
        "web_entry_installed": layout.web_entry_script.is_file(),
        "current": str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
        "previous": str(prev) if (prev := read_symlink_target(layout.previous_link)) else None,
        "releases": releases,
        "deploy_git_present": (layout.host_home / "deploy.git" / "HEAD").is_file(),
        "shared_pools": {
            kind: sorted(p.name for p in (pools / kind).iterdir())
            if (pools / kind).is_dir()
            else []
            for kind in ("node_modules", "web-builds")
        },
    }
    _ = sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    return 0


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
            "meiva_meta_harness.deploy_tools.cli",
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


def _run_fleet_command(args: _CliArgs, *, argv: Sequence[str]) -> int:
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


def _run_inspect_command(args: _CliArgs) -> int:
    inspected = inspect_release(args.home, args.release_id)
    if inspected is None:
        _ = sys.stderr.write(f"No deploy record for {args.release_id} under {args.home}\n")
        return 1
    text, doc = inspected
    _ = sys.stdout.write((json.dumps(doc, indent=2) if args.as_json else text) + "\n")
    return 0


def main(argv: Sequence[str]) -> int:
    resolved_user_home = resolve_user_home().resolve()
    default_home = host_home(os.environ, user_home=resolved_user_home)
    default_repo = Path.cwd()
    parser = argparse.ArgumentParser(
        description="Unified host layout, self-update, and LaunchAgent tooling."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _register_host_commands(subparsers, default_home)
    harness = subparsers.add_parser("harness", help="Install the independent Meiva Harness.")
    install = harness.add_subparsers(dest="subcommand", required=True).add_parser("install")
    _ = install.add_argument("--source", type=Path, required=True)
    _ = install.add_argument("--sha", dest="harness_sha", required=True)
    _ = install.add_argument("--host-home", dest="home", type=Path, required=True)
    _register_status(subparsers, default_home)
    _register_fleet_command(subparsers, resolved_user_home, default_repo)
    _register_inspect_command(subparsers, default_home)

    args = _CliArgs()
    _ = parser.parse_args(list(argv), namespace=args)

    if args.command == "harness":
        from base.native_process.os_platform import Platform
        from meiva_meta_harness.host_deploy import default_run_subprocess, select_deployment

        platform = Platform.current().system
        result = install_harness(
            source=args.source,
            sha=args.harness_sha,
            host_home=args.home,
            user_home=resolved_user_home,
            uid=os.geteuid(),
            run=default_run_subprocess,
            indexer_backend=lambda: select_deployment(
                platform=platform,
                run_subprocess=default_run_subprocess,
                sleep=time.sleep,
                monotonic=time.monotonic,
            ),
        )
        _ = sys.stdout.write(f"{result}\n")
        return 0
    if args.command == "status":
        return _run_status_command(args.home)
    if args.command == "inspect":
        return _run_inspect_command(args)
    if args.command == "fleet":
        return _run_fleet_command(args, argv=argv)
    if args.command == "host":
        return _run_host_command(args, resolved_user_home, argv)
    raise ValueError(f"unknown command {args.command}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
