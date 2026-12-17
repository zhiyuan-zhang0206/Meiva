from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from services.agent_runner.agent_host.invocation.host_runtime.registry import host_json_ops
from services.agent_runner.host_deploy.contracts import resolve_host_config_path
from services.agent_runner.host_deploy.node_deploy import (
    finalize_local_token_file,
    migrate_local_token_file,
)

from .contracts import DeployResult, HostLayout, PruneResult
from .deploy_report import inspect_release, render_fleet_timings
from .fleet import default_runner, deploy_fleet, load_fleet_config
from .fs_ops import read_symlink_target
from .node_deploy import build_default_deployer


def _parse_env_items(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"Expected KEY=VALUE for --env, got: {item!r}")
        parsed[key] = value
    return parsed


def _emit_deploy_result(res: DeployResult) -> None:
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")


def _emit_prune_result(res: PruneResult) -> None:
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")


def _add_host_flags(sub: argparse.ArgumentParser, default_home: Path) -> None:
    _ = sub.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
    _ = sub.add_argument("--config", type=Path, default=None)
    _ = sub.add_argument("--user-home", type=Path, default=None)
    _ = sub.add_argument("--port", type=int, default=18281)
    _ = sub.add_argument("--browser-port", type=int, default=8280)
    _ = sub.add_argument("--label", default=None)
    _ = sub.add_argument("--node", dest="node_name", default=None)


def _register_host_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    host_parser = subparsers.add_parser("host", help="Deploy or roll back agent-host.")
    host_sub = host_parser.add_subparsers(dest="subcommand", required=True)

    render = host_sub.add_parser("render-plist")
    _add_host_flags(render, default_home)
    _ = render.add_argument(
        "--entry-script", type=Path, default=Path(__file__).with_name("node_entry.py")
    )
    _ = render.add_argument("--python-bin", type=Path, default=None)
    _ = render.add_argument("--meiva-home", type=Path, default=None)
    _ = render.add_argument(
        "--extra-path", default="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    )
    _ = render.add_argument("--env", dest="env_items", action="append", default=[])
    _ = render.add_argument("--extra-arg", dest="extra_args", action="append", default=[])

    stage = host_sub.add_parser("stage")
    _add_host_flags(stage, default_home)
    _ = stage.add_argument("--source", type=Path, required=True)
    _ = stage.add_argument("--release", default=None)
    _ = stage.add_argument("--sha", default=None)
    _ = stage.add_argument("--venv", type=Path, default=None)
    _ = stage.add_argument("--copy-source", action="store_true")

    activate = host_sub.add_parser("activate")
    _add_host_flags(activate, default_home)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--drain-timeout-s", type=float, default=120.0)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--force", action="store_true")
    _ = activate.add_argument("--detached", action="store_true")

    rollback = host_sub.add_parser("rollback")
    _add_host_flags(rollback, default_home)
    _ = rollback.add_argument("--health-timeout-s", type=float, default=30.0)

    registry = host_sub.add_parser(
        "registry",
        help="Import, shrink or export the host.json Agent registry held in state/host.db.",
    )
    _ = registry.add_argument("action", choices=("import", "shrink", "export"))
    _ = registry.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
    _ = registry.add_argument("--config", type=Path, default=None)

    token_file = host_sub.add_parser(
        "token-file",
        help="Migrate the host-local token file to its current name, or finalize the rename.",
    )
    _ = token_file.add_argument("action", choices=("migrate", "finalize"))
    _ = token_file.add_argument(
        "--home", "--host-home", dest="home", type=Path, default=default_home
    )
    _ = token_file.add_argument("--config", type=Path, default=None)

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
        help="Controller host home providing host.json/node-key.hex/deploy-artifacts for peer deploy.",
    )
    _ = fleet.add_argument("--dry-run", action="store_true", default=False)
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
    port: int
    browser_port: int | None
    label: str | None
    node_name: str | None
    entry_script: Path
    python_bin: Path | None
    node_bin: Path | None
    meiva_home: Path | None
    extra_path: str
    env_items: list[str]
    extra_args: list[str]
    source: Path
    release: str | None
    sha: str | None
    venv: Path | None
    copy_source: bool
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
    force_rebuild: bool
    release_id: str
    as_json: bool


def _run_registry_command(args: _CliArgs) -> int:
    home = args.home.resolve()
    config = resolve_host_config_path(home) if args.config is None else args.config.resolve()
    return host_json_ops.main([args.action, "--home", str(home), "--config", str(config)])


def _run_token_file_command(args: _CliArgs) -> int:
    home = args.home.resolve()
    config = resolve_host_config_path(home) if args.config is None else args.config.resolve()
    step = (migrate_local_token_file if args.action == "migrate" else finalize_local_token_file)(
        home, config
    )
    _ = sys.stdout.write(json.dumps(asdict(step), indent=2) + "\n")
    return 0


def _run_host_command(args: _CliArgs, user_home: Path) -> int:
    if args.subcommand == "registry":
        return _run_registry_command(args)
    if args.subcommand == "token-file":
        return _run_token_file_command(args)
    deployer = build_default_deployer(
        home=args.home,
        config=args.config,
        user_home=user_home if args.user_home is None else args.user_home,
        port=args.port,
        browser_port=args.browser_port,
        label=args.label,
        node_name=args.node_name,
    )
    if args.subcommand == "render-plist":
        _ = sys.stdout.buffer.write(
            deployer.render_plist(
                entry_script=args.entry_script,
                python_bin=args.python_bin,
                meiva_home=args.meiva_home,
                extra_path=args.extra_path,
                extra_env=_parse_env_items(args.env_items),
                extra_args=args.extra_args,
            )
        )
        return 0
    if args.subcommand == "prune":
        _emit_prune_result(deployer.prune(keep=args.keep, dry_run=not args.apply))
        return 0
    if args.subcommand == "stage":
        res = deployer.stage(
            args.source,
            release_id=args.release,
            sha=args.sha,
            venv_path=args.venv,
            copy_source=args.copy_source,
        )
    elif args.subcommand == "activate":
        if args.release is None:
            raise ValueError("--release is required")
        res = deployer.activate(
            args.release,
            drain_timeout_s=args.drain_timeout_s,
            health_timeout_s=args.health_timeout_s,
            force=args.force,
            detached=args.detached,
        )
    else:
        res = deployer.rollback(health_timeout_s=args.health_timeout_s)
    _emit_deploy_result(res)
    return 0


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
            for kind in ("venvs", "node_modules", "web-builds")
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


def _run_fleet_command(args: _CliArgs, *, owner_uid: int) -> int:
    if args.config is None:
        raise ValueError("--config is required")
    cfg = load_fleet_config(args.config)
    result = deploy_fleet(
        cfg,
        repo_path=args.repo,
        ref=args.ref,
        target_names=_parse_targets_arg(args.targets),
        dry_run=args.dry_run,
        controller_home=args.controller_home,
        owner_uid=owner_uid,
        runner=default_runner,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        sleep=time.sleep,
        mint_nonce=lambda: secrets.token_hex(16),
        force_rebuild=args.force_rebuild,
    )
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    if not result.dry_run:
        _ = sys.stderr.write("\n" + render_fleet_timings(result) + "\n")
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
    user_home = Path.home().resolve()
    default_home = user_home / ".meiva" / "host"
    default_repo = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(
        description="Unified host layout, self-update, rollback, and LaunchAgent tooling."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _register_host_commands(subparsers, default_home)
    _register_status(subparsers, default_home)
    _register_fleet_command(subparsers, user_home, default_repo)
    _register_inspect_command(subparsers, default_home)

    args = _CliArgs()
    _ = parser.parse_args(list(argv), namespace=args)

    if args.command == "status":
        return _run_status_command(args.home)
    if args.command == "inspect":
        return _run_inspect_command(args)
    if args.command == "fleet":
        return _run_fleet_command(args, owner_uid=os.geteuid())
    if args.command == "host":
        return _run_host_command(args, user_home)
    raise ValueError(f"unknown command {args.command}")
