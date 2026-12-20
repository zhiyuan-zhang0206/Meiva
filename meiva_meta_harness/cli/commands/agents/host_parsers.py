from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from uuid import UUID


def _h_agents_configure(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.agents.node_client import run_runtime_command

    return run_runtime_command(args)


def _add_host_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--host-config",
        dest="host_config",
        type=Path,
        default=None,
        help="local Agent Host host.json, for its loopback port and credential",
    )


def add_host_parsers(
    agents_sub: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    integer_or_uuid: Callable[[str], int | UUID],
) -> None:
    """Register the local Agent Host subcommand (`configure`)."""
    configure = agents_sub.add_parser(
        "configure", help="change the local Agent Host runtime for subsequent turns"
    )
    configure.add_argument("agent_id", type=integer_or_uuid)
    _add_host_config_arg(configure)
    act = configure.add_mutually_exclusive_group(required=True)
    act.add_argument("--model", help="explicit provider model")
    act.add_argument("--clear", action="store_true", help="restore the birth configuration")
    configure.add_argument("--harness", choices=["codex", "claude_code", "antigravity", "meiva"])
    configure.add_argument("--reasoning-effort")
    configure.add_argument(
        "--message",
        help=(
            "letter for the successor on a harness switch, up to 64 KiB UTF-8. "
            "Write it like a compact summary: goal, current state, decisions and why, "
            "done and next, and relevant files and IDs"
        ),
    )
    configure.add_argument(
        "--quota-fallback",
        help="ordered JSON array of harness, model and optional reasoning_effort entries",
    )
    configure.set_defaults(func=_h_agents_configure)
