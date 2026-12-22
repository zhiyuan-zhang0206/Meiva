# meiva:note
# `meiva` CLI argparse surface — per-domain parser builders + their `_h_*` handlers.
#
# `meiva_meta_harness.cli.main` imports this package at module level (settings-free: nothing here imports runtime
# command modules / configuration, so ``meiva --help`` builds the tree on a host with no .env)
# and calls :func:`build_parser` from ``main()``. Each builder binds its own module's handler
# directly (``set_defaults(func=_h_x)``); a handler is exercised by parsing an argv and calling the
# bound ``func`` with the namespace the entry would have built. Handlers lazy-import their
# ``cmd_*`` implementation so the Settings load stays deferred to dispatch time — see the
# ``meiva_meta_harness.cli.main`` module docstring.
#
# One module per domain:
#
# - ``bridge`` — this machine's Bridge and a claimed session's Inbox
# - ``firewall`` — the macOS Application Firewall allowlist of this host
# - ``meiva_meta_harness.cli.commands.agents.parsers`` — agents + notices, beside their implementations
# - ``meiva_meta_harness.cli.commands.agents.impersonation_parsers`` — external sessions and relays
# - ``logs`` — local log rotation and retention
# - ``meiva_meta_harness.cli.commands.extensions.parsers`` — skill, MCP and memory
# - ``management`` — schedules

from __future__ import annotations

import argparse
from typing import TypeGuard

from meiva_meta_harness.cli.commands.agents.parsers import (
    add_agents_parser,
    node_connection,
    select_node_mode,
)
from meiva_meta_harness.cli.commands.extensions.parsers.mcp import (
    add_mcp_parser,
    add_memory_parser,
)
from meiva_meta_harness.cli.commands.extensions.parsers.skill import add_skill_parser
from meiva_meta_harness.cli.parsers.bridge import add_bridge_parser
from meiva_meta_harness.cli.parsers.computer import add_computer_parser
from meiva_meta_harness.cli.parsers.firewall import add_firewall_parser
from meiva_meta_harness.cli.parsers.fleet import add_fleet_parser
from meiva_meta_harness.cli.parsers.harness import add_harness_parser
from meiva_meta_harness.cli.parsers.host import add_host_lifecycle_parsers
from meiva_meta_harness.cli.parsers.logs import add_logs_parser
from meiva_meta_harness.cli.parsers.management import add_schedules_parser
from meiva_meta_harness.cli.parsers.permissions import add_permissions_parser
from meiva_meta_harness.cli.parsers.root import add_root_parser
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection

__all__ = ["build_parser", "command_options", "node_connection", "parse_args"]


def build_parser() -> argparse.ArgumentParser:
    # meiva:note
    # Build the full `meiva` argparse tree; each subparser binds ``func=`` here. The registration
    # order below IS the `meiva --help` listing order — keep it in sync with the command surface.
    parser = argparse.ArgumentParser(
        prog="meiva",
        description="Meiva host user commands: agents, schedules, extensions and logs.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    add_host_lifecycle_parsers(sub)
    add_root_parser(sub)
    add_fleet_parser(sub)
    add_harness_parser(sub)
    add_bridge_parser(sub)
    add_firewall_parser(sub)
    add_permissions_parser(sub)
    add_computer_parser(sub)
    add_logs_parser(sub)
    add_agents_parser(sub)
    add_schedules_parser(sub)
    add_skill_parser(sub)
    add_mcp_parser(sub)
    add_memory_parser(sub)

    return parser


def parse_args(
    argv: list[str],
    *,
    node_connection: LocalHostConnection | None = None,
) -> argparse.Namespace:
    # meiva:note
    # Parse the user command without dispatch or Settings construction. The entry names the
    # arguments it parsed; nothing here reads `sys.argv`. Help and invalid arguments retain
    # argparse's output and SystemExit codes.
    parser = build_parser()
    args = parser.parse_args(argv)
    select_node_mode(parser, args, node_connection=node_connection)
    return args


def _is_subparsers_action(
    action: argparse.Action,
) -> TypeGuard[argparse._SubParsersAction[argparse.ArgumentParser]]:
    return isinstance(action, argparse._SubParsersAction)


def command_options() -> dict[tuple[str, ...], set[str]]:
    # meiva:note
    # Long options accepted at each command path, including the `meiva` root. Aliases have their
    # own paths. Options belong only to the parser accepting them, so an option of one verb never
    # certifies the same spelling on another. Return a fresh snapshot for documentation checks
    # without loading command runtimes.
    root = build_parser()
    by_path: dict[tuple[str, ...], set[str]] = {}
    pending: list[tuple[tuple[str, ...], argparse.ArgumentParser]] = [(("meiva",), root)]
    while pending:
        path, parser = pending.pop()
        by_path[path] = {
            option
            for action in parser._actions
            for option in action.option_strings
            if option.startswith("--")
        }
        for action in parser._actions:
            if _is_subparsers_action(action):
                pending.extend(((*path, name), child) for name, child in action.choices.items())
    return by_path
