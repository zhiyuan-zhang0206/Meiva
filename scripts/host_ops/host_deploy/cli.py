"""Host-home maintenance verbs; `cutover_bootstrap` is the deploy path."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from services.agent_runner.host_deploy.contracts import HostLayout, resolve_host_config_path
from services.agent_runner.host_deploy.fs_ops import prune_releases, read_symlink_target
from services.agent_runner.host_deploy.node_deploy import (
    finalize_local_token_file,
    migrate_local_token_file,
)
from services.agent_runner.host_deploy.plist import DEFAULT_EXTRA_PATH, render_host_plist


def _parse_env_items(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"Expected KEY=VALUE for --env, got: {item!r}")
        parsed[key] = value
    return parsed


def _register_host_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    default_home: Path,
) -> None:
    host_parser = subparsers.add_parser("host", help="Maintain a host home.")
    host_sub = host_parser.add_subparsers(dest="subcommand", required=True)

    render = host_sub.add_parser(
        "render-plist",
        help="Print a new host's first LaunchAgent plist; the cutover derives every later one.",
    )
    _ = render.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
    _ = render.add_argument("--config", type=Path, default=None)
    _ = render.add_argument("--user-home", type=Path, default=None)
    _ = render.add_argument("--label", required=True)
    _ = render.add_argument("--python-bin", type=Path, required=True)
    _ = render.add_argument("--meiva-home", type=Path, default=None)
    _ = render.add_argument("--extra-path", default=DEFAULT_EXTRA_PATH)
    _ = render.add_argument("--env", dest="env_items", action="append", default=[])
    _ = render.add_argument("--extra-arg", dest="extra_args", action="append", default=[])

    token_file = host_sub.add_parser(
        "token-file",
        help="Migrate the host-local token file to its current name, or finalize the rename.",
    )
    _ = token_file.add_argument("action", choices=("migrate", "finalize"))
    _ = token_file.add_argument(
        "--home", "--host-home", dest="home", type=Path, default=default_home
    )
    _ = token_file.add_argument("--config", type=Path, default=None)

    prune = host_sub.add_parser("prune", help="List old releases to remove; --apply removes them.")
    _ = prune.add_argument("--home", "--host-home", dest="home", type=Path, default=default_home)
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


class _CliArgs(argparse.Namespace):
    command: str
    subcommand: str
    home: Path
    config: Path | None
    user_home: Path | None
    label: str
    python_bin: Path
    meiva_home: Path | None
    extra_path: str
    env_items: list[str]
    extra_args: list[str]
    keep: int
    apply: bool
    action: str


def _run_token_file_command(args: _CliArgs) -> int:
    home = args.home.resolve()
    config = resolve_host_config_path(home) if args.config is None else args.config.resolve()
    step = (migrate_local_token_file if args.action == "migrate" else finalize_local_token_file)(
        home, config
    )
    _ = sys.stdout.write(json.dumps(asdict(step), indent=2) + "\n")
    return 0


def _run_render_plist_command(args: _CliArgs) -> int:
    home = args.home.resolve()
    rendered = render_host_plist(
        host_home=home,
        config_path=resolve_host_config_path(home) if args.config is None else args.config,
        user_home=Path.home() if args.user_home is None else args.user_home,
        entry_script=home / "bin" / "node_entry.py",
        python_bin=args.python_bin,
        label=args.label,
        meiva_home=args.meiva_home,
        extra_path=args.extra_path,
        extra_env=_parse_env_items(args.env_items),
        extra_args=args.extra_args,
    )
    _ = sys.stdout.buffer.write(rendered)
    return 0


def _run_prune_command(args: _CliArgs) -> int:
    layout = HostLayout(args.home.resolve())
    result = prune_releases(
        layout.releases_dir,
        current_link=layout.current_link,
        previous_link=layout.previous_link,
        keep=args.keep,
        dry_run=not args.apply,
    )
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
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


def main(argv: Sequence[str]) -> int:
    default_home = Path.home().resolve() / ".meiva" / "host"
    parser = argparse.ArgumentParser(
        description=(
            "Host-home maintenance. Deploys go through "
            "`python -m scripts.host_ops.host_deploy.cutover_bootstrap`; a rollback is a cutover "
            "to the earlier commit."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _register_host_commands(subparsers, default_home)
    _register_status(subparsers, default_home)

    args = _CliArgs()
    _ = parser.parse_args(list(argv), namespace=args)

    if args.command == "status":
        return _run_status_command(args.home)
    if args.subcommand == "token-file":
        return _run_token_file_command(args)
    if args.subcommand == "render-plist":
        return _run_render_plist_command(args)
    return _run_prune_command(args)
