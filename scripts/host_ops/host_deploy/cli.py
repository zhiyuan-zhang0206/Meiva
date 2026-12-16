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

from .adopt import AdoptionSpec, apply_adoption
from .contracts import DeployResult, HostLayout, PruneResult
from .deploy_report import inspect_release, render_fleet_timings
from .fleet import TransportMode, default_runner, deploy_fleet, load_fleet_config
from .fs_ops import read_symlink_target
from .node_deploy import build_default_deployer
from .web_deploy import build_default_web_deployer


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


def _add_web_flags(sub: argparse.ArgumentParser, default_home: Path) -> None:
    _ = sub.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
    _ = sub.add_argument("--user-home", type=Path, default=None)
    _ = sub.add_argument("--port", type=int, default=8290)
    _ = sub.add_argument("--gateway-port", type=int, default=8280)
    _ = sub.add_argument("--bind-host", default="127.0.0.1")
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

    prune = host_sub.add_parser("prune")
    _add_host_flags(prune, default_home)
    _ = prune.add_argument("--keep", type=int, default=5)
    mode = prune.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true", default=False)
    _ = mode.add_argument("--dry-run", action="store_false", dest="apply")


def _register_web_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    web_parser = subparsers.add_parser("web", help="Deploy or roll back Next.js web UI.")
    web_sub = web_parser.add_subparsers(dest="subcommand", required=True)

    render = web_sub.add_parser("render-plist")
    _add_web_flags(render, default_home)
    _ = render.add_argument(
        "--entry-script", type=Path, default=Path(__file__).with_name("web_entry.py")
    )
    _ = render.add_argument("--python-bin", type=Path, default=None)
    _ = render.add_argument("--node-bin", type=Path, default=None)
    _ = render.add_argument(
        "--extra-path", default="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    )
    _ = render.add_argument("--env", dest="env_items", action="append", default=[])
    _ = render.add_argument("--extra-arg", dest="extra_args", action="append", default=[])

    stage = web_sub.add_parser("stage")
    _add_web_flags(stage, default_home)
    _ = stage.add_argument("--source", type=Path, required=True)
    _ = stage.add_argument("--release", default=None)
    _ = stage.add_argument("--sha", default=None)
    _ = stage.add_argument("--copy-source", action="store_true")

    activate = web_sub.add_parser("activate")
    _add_web_flags(activate, default_home)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--detached", action="store_true")

    rollback = web_sub.add_parser("rollback")
    _add_web_flags(rollback, default_home)
    _ = rollback.add_argument("--health-timeout-s", type=float, default=30.0)

    prune = web_sub.add_parser("prune")
    _add_web_flags(prune, default_home)
    _ = prune.add_argument("--keep", type=int, default=5)
    mode = prune.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true", default=False)
    _ = mode.add_argument("--dry-run", action="store_false", dest="apply")


def _register_adopt_and_status(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    adopt = subparsers.add_parser("adopt", help="Adopt legacy layout and render LaunchAgents.")
    _ = adopt.add_argument("--host-home", "--home", dest="home", type=Path, default=default_home)
    _ = adopt.add_argument("--node", dest="node_name", required=True)
    _ = adopt.add_argument("--user-home", type=Path, default=None)
    _ = adopt.add_argument("--launch-agents-dir", type=Path, default=None)
    _ = adopt.add_argument("--python-bin", type=Path, default=None)
    _ = adopt.add_argument("--node-bin", type=Path, default=None)
    _ = adopt.add_argument("--meiva-home", type=Path, default=None)
    _ = adopt.add_argument("--host-port", type=int, default=18281)
    _ = adopt.add_argument("--browser-port", type=int, default=8280)
    _ = adopt.add_argument("--web-port", type=int, default=8290)
    _ = adopt.add_argument("--bind-host", default="127.0.0.1")
    _ = adopt.add_argument("--legacy-host-home", type=Path, default=None)
    _ = adopt.add_argument("--legacy-web-dir", type=Path, default=None)
    _ = adopt.add_argument(
        "--legacy-plist", dest="legacy_plists", type=Path, action="append", default=[]
    )
    _ = adopt.add_argument("--backup-dir", type=Path, default=None)
    _ = adopt.add_argument("--host-env", action="append", default=[])
    _ = adopt.add_argument("--web-env", action="append", default=[])
    _ = adopt.add_argument("--extra-host-arg", action="append", default=[])
    mode = adopt.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true", default=False)
    _ = mode.add_argument("--dry-run", action="store_false", dest="apply")

    status = subparsers.add_parser("status", help="Inspect unified host layout.")
    _ = status.add_argument("--host-home", "--home", dest="home", type=Path, default=default_home)


def _register_fleet_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    user_home: Path,
    default_repo: Path,
) -> None:
    fleet = subparsers.add_parser(
        "fleet", help="Deploy backend and/or web across configured fleet hosts."
    )
    _ = fleet.add_argument(
        "--config",
        type=Path,
        default=user_home / ".meiva" / "fleet-deploy.json",
    )
    _ = fleet.add_argument("--repo", type=Path, default=default_repo)
    _ = fleet.add_argument("--ref", default="origin/main")
    _ = fleet.add_argument("--targets", default=None)
    scope = fleet.add_mutually_exclusive_group()
    _ = scope.add_argument("--backend-only", action="store_true", default=False)
    _ = scope.add_argument("--web-only", action="store_true", default=False)
    _ = fleet.add_argument(
        "--transport",
        choices=("peer", "ssh", "auto"),
        default="auto",
        help="Rollout transport: peer (:18282), ssh fallback, or auto.",
    )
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
    gateway_port: int
    host_port: int
    web_port: int
    bind_host: str
    label: str | None
    node_name: str | None
    entry_script: Path
    python_bin: Path | None
    node_bin: Path | None
    meiva_home: Path | None
    extra_path: str
    env_items: list[str]
    extra_args: list[str]
    host_env: list[str]
    web_env: list[str]
    extra_host_arg: list[str]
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
    legacy_host_home: Path | None
    legacy_web_dir: Path | None
    legacy_plists: list[Path]
    backup_dir: Path | None
    repo: Path
    ref: str
    targets: str | None
    backend_only: bool
    web_only: bool
    transport: TransportMode
    controller_home: Path | None
    dry_run: bool
    force_rebuild: bool
    release_id: str
    as_json: bool


def _run_host_command(args: _CliArgs, user_home: Path) -> int:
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


def _run_web_command(args: _CliArgs, user_home: Path, uid: int) -> int:
    deployer = build_default_web_deployer(
        home=args.home,
        user_home=user_home if args.user_home is None else args.user_home,
        uid=uid,
        port=args.port,
        gateway_port=args.gateway_port,
        bind_host=args.bind_host,
        label=args.label,
        node_name=args.node_name,
    )
    if args.subcommand == "render-plist":
        _ = sys.stdout.buffer.write(
            deployer.render_plist(
                entry_script=args.entry_script,
                python_bin=args.python_bin,
                node_bin=args.node_bin,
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
            copy_source=args.copy_source,
        )
    elif args.subcommand == "activate":
        if args.release is None:
            raise ValueError("--release is required")
        res = deployer.activate(
            args.release,
            health_timeout_s=args.health_timeout_s,
            detached=args.detached,
        )
    else:
        res = deployer.rollback(health_timeout_s=args.health_timeout_s)
    _emit_deploy_result(res)
    return 0


def _run_status_command(host_home: Path) -> int:
    layout = HostLayout(host_home.resolve())
    host_releases = (
        sorted(p.name for p in layout.releases_dir.iterdir() if p.is_dir())
        if layout.releases_dir.is_dir()
        else []
    )
    web_releases = (
        sorted(p.name for p in layout.web_releases_dir.iterdir() if p.is_dir())
        if layout.web_releases_dir.is_dir()
        else []
    )
    payload = {
        "host_home": str(layout.host_home),
        "node_entry_installed": layout.node_entry_script.is_file(),
        "web_entry_installed": layout.web_entry_script.is_file(),
        "host_current": str(cur) if (cur := read_symlink_target(layout.current_link)) else None,
        "host_previous": str(prev) if (prev := read_symlink_target(layout.previous_link)) else None,
        "host_releases": host_releases,
        "web_current": str(wcur)
        if (wcur := read_symlink_target(layout.web_current_link))
        else None,
        "web_previous": str(wprev)
        if (wprev := read_symlink_target(layout.web_previous_link))
        else None,
        "web_releases": web_releases,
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
        backend=not args.web_only,
        web=not args.backend_only,
        dry_run=args.dry_run,
        transport=args.transport,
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
    _register_web_commands(subparsers, default_home)
    _register_adopt_and_status(subparsers, default_home)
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
    if args.command == "web":
        return _run_web_command(args, user_home, os.geteuid())

    resolved_user_home = user_home if args.user_home is None else args.user_home.resolve()
    agents_dir = (
        resolved_user_home / "Library" / "LaunchAgents"
        if args.launch_agents_dir is None
        else args.launch_agents_dir.resolve()
    )
    if args.node_name is None:
        raise ValueError("--node is required")
    spec = AdoptionSpec(
        host_home=args.home,
        node_name=args.node_name,
        user_home=resolved_user_home,
        launch_agents_dir=agents_dir,
        python_bin=Path(sys.executable) if args.python_bin is None else args.python_bin,
        node_bin=args.node_bin,
        meiva_home=args.meiva_home,
        host_port=args.host_port,
        browser_port=args.browser_port or 8280,
        web_port=args.web_port,
        bind_host=args.bind_host,
        legacy_host_home=args.legacy_host_home,
        legacy_web_dir=args.legacy_web_dir,
        legacy_plists=tuple(args.legacy_plists),
        backup_dir=args.backup_dir,
        extra_host_args=tuple(args.extra_host_arg),
        host_env=_parse_env_items(args.host_env),
        web_env=_parse_env_items(args.web_env),
    )
    report = apply_adoption(spec, now=datetime.now(UTC), dry_run=not args.apply)
    _ = sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    return 0
