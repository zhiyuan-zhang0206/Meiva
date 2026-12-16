from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from services.agent_runner.host_deploy import (
    DEFAULT_HOST_LABEL,
    Clock,
    CoreNodeDeployer,
    DetachedSpawner,
    HealthProbe,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    host_plist_label,
)
from services.agent_runner.host_deploy.contracts import resolve_host_config_path


@dataclass(slots=True)
class NodeDeployer(CoreNodeDeployer):
    uid: int = os.geteuid()  # type: ignore[assignment]
    clock: Clock = lambda: datetime.now(UTC)
    monotonic: Monotonic = time.monotonic
    sleep: Sleep = time.sleep
    run_subprocess: SubprocessRunner = default_run_subprocess
    probe_url: UrlProbe = default_probe_url
    probe_health: HealthProbe | None = None
    spawn_detached: DetachedSpawner = default_spawn_detached
    graceful_timeout_s: float = 30.0
    path_env: str = os.environ.get("PATH", "/usr/bin:/bin")  # type: ignore[assignment]
    python_executable: Path | None = Path(sys.executable)


def build_default_deployer(
    *,
    home: Path,
    config: Path | None = None,
    user_home: Path | None = None,
    port: int = 18281,
    browser_port: int | None = None,
    label: str | None = None,
    node_name: str | None = None,
) -> NodeDeployer:
    resolved_home = home.resolve()
    resolved_label = (
        label
        if label is not None
        else (host_plist_label(node_name) if node_name is not None else DEFAULT_HOST_LABEL)
    )
    return NodeDeployer(
        home=resolved_home,
        config_path=(
            resolve_host_config_path(resolved_home) if config is None else config.resolve()
        ),
        user_home=(Path.home() if user_home is None else user_home).resolve(),
        port=port,
        browser_port=browser_port,
        label=resolved_label,
        uid=os.geteuid(),
    )


def _add_common_flags(sub: argparse.ArgumentParser) -> None:
    _ = sub.add_argument(
        "--home", "--host-home", dest="home", type=Path, default=Path.home() / ".meiva" / "host"
    )
    _ = sub.add_argument("--config", type=Path, default=None)
    _ = sub.add_argument("--user-home", type=Path, default=None)
    _ = sub.add_argument("--port", type=int, default=18281)
    _ = sub.add_argument("--browser-port", type=int, default=8280)
    _ = sub.add_argument("--label", default=None)
    _ = sub.add_argument("--node", dest="node_name", default=None)


class _DeployArgs(argparse.Namespace):
    command: str
    home: Path
    config: Path | None
    user_home: Path | None
    port: int
    browser_port: int | None
    label: str | None
    node_name: str | None
    entry_script: Path
    python_bin: Path | None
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


def _parse_env_items(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"Expected KEY=VALUE for --env, got: {item!r}")
        parsed[key] = value
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safe self-updating deploy/rollback tool for agent-host."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render-plist")
    _add_common_flags(render)
    _ = render.add_argument(
        "--entry-script", type=Path, default=Path(__file__).with_name("node_entry.py")
    )
    _ = render.add_argument("--python-bin", type=Path, default=None)
    _ = render.add_argument("--meiva-home", type=Path, default=None)
    _ = render.add_argument(
        "--extra-path",
        default="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    )
    _ = render.add_argument("--env", dest="env_items", action="append", default=[])
    _ = render.add_argument("--extra-arg", dest="extra_args", action="append", default=[])

    stage = subparsers.add_parser("stage")
    _add_common_flags(stage)
    _ = stage.add_argument("--source", type=Path, required=True)
    _ = stage.add_argument("--release", default=None)
    _ = stage.add_argument("--sha", default=None)
    _ = stage.add_argument("--venv", type=Path, default=None)
    _ = stage.add_argument("--copy-source", action="store_true")

    activate = subparsers.add_parser("activate")
    _add_common_flags(activate)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--drain-timeout-s", type=float, default=120.0)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--force", action="store_true")
    _ = activate.add_argument("--detached", action="store_true")

    rollback = subparsers.add_parser("rollback")
    _add_common_flags(rollback)
    _ = rollback.add_argument("--health-timeout-s", type=float, default=30.0)

    prune = subparsers.add_parser("prune")
    _add_common_flags(prune)
    _ = prune.add_argument("--keep", type=int, default=5)
    mode = prune.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true", default=False)
    _ = mode.add_argument("--dry-run", action="store_false", dest="apply")
    return parser


def main(argv: Sequence[str]) -> int:
    args = _DeployArgs()
    _ = _build_parser().parse_args(list(argv), namespace=args)
    deployer = build_default_deployer(
        home=args.home,
        config=args.config,
        user_home=args.user_home,
        port=args.port,
        browser_port=args.browser_port,
        label=args.label,
        node_name=args.node_name,
    )
    if args.command == "render-plist":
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
    if args.command == "prune":
        pruned = deployer.prune(keep=args.keep, dry_run=not args.apply)
        _ = sys.stdout.write(
            json.dumps(
                {
                    "releases_dir": pruned.releases_dir,
                    "kept": list(pruned.kept),
                    "removed": list(pruned.removed),
                    "protected": list(pruned.protected),
                    "dry_run": pruned.dry_run,
                },
                indent=2,
            )
            + "\n"
        )
        return 0
    if args.command == "stage":
        res = deployer.stage(
            args.source,
            release_id=args.release,
            sha=args.sha,
            venv_path=args.venv,
            copy_source=args.copy_source,
        )
    elif args.command == "activate":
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
    _ = sys.stdout.write(
        json.dumps(
            {
                "release_id": res.release_id,
                "status": res.status,
                "current_target": res.current_target,
                "previous_target": res.previous_target,
                "backup_dir": res.backup_dir,
                "message": res.message,
            },
            indent=2,
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
