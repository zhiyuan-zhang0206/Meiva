from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from uuid import UUID


def _h_agents_configure(args: argparse.Namespace) -> int:
    from cli.commands.agents.node_client import run_runtime_command

    return run_runtime_command(args)


def _h_agents_reconcile(args: argparse.Namespace) -> int:
    from cli.commands.agents.node_client import run_reconcile_command

    return run_reconcile_command(args)


def _h_agents_settle(args: argparse.Namespace) -> int:
    from cli.commands.agents.node_client import run_settle_command

    return run_settle_command(args)


def _add_host_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--host-config",
        dest="host_config",
        type=Path,
        default=Path("~/.meiva/host/host.json"),
        help="local Agent Host host.json (or legacy node.json), for its loopback port and credential",
    )


def add_host_parsers(
    agents_sub: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    integer_or_uuid: Callable[[str], int | UUID],
) -> None:
    """Register local Agent Host subcommands (`configure`, `reconcile`, `settle`)."""
    configure = agents_sub.add_parser(
        "configure", help="change the local Agent Host runtime for subsequent turns"
    )
    configure.add_argument("agent_id", type=integer_or_uuid)
    _add_host_config_arg(configure)
    act = configure.add_mutually_exclusive_group(required=True)
    act.add_argument("--model", help="explicit provider model")
    act.add_argument("--clear", action="store_true", help="restore the birth configuration")
    configure.add_argument("--harness", choices=["codex", "claude_code", "antigravity"])
    configure.add_argument("--reasoning-effort")
    configure.set_defaults(func=_h_agents_configure)

    reconcile = agents_sub.add_parser(
        "reconcile", help="reconcile an agent turn awaiting external interruption proof"
    )
    reconcile.add_argument("agent_id", type=integer_or_uuid)
    _add_host_config_arg(reconcile)
    reconcile.add_argument("--inbox-id", type=int, required=True, help="turn inbox id")
    reconcile.add_argument(
        "--generation", type=int, required=True, help="host placement generation (0 is valid)"
    )
    reconcile.add_argument("--session-id", default=None, help="provider session id")
    reconcile.add_argument("--provider-turn-id", default=None, help="provider turn id")
    reconcile.add_argument("--dry-run", action="store_true", help="validate without recording")
    reconcile.set_defaults(func=_h_agents_reconcile)

    settle = agents_sub.add_parser(
        "settle",
        help="settle a turn stuck in reconciliation_required as failed/interrupted and release "
        "the agent's queued messages",
    )
    settle.add_argument("agent_id", type=integer_or_uuid)
    _add_host_config_arg(settle)
    settle.add_argument("--inbox-id", type=int, required=True, help="turn inbox id")
    settle.add_argument(
        "--generation", type=int, required=True, help="host placement generation (0 is valid)"
    )
    settle.add_argument("--dry-run", action="store_true", help="validate without recording")
    settle.set_defaults(func=_h_agents_settle)
