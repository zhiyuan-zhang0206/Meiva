"""`meiva computer` — computer-use daemon discovery and user verbs.

Builder plus its `_h_*` handlers; handlers lazy-import the implementations from
``meiva_meta_harness.cli.commands`` so parser building never loads Settings (see the ``meiva_meta_harness.cli.main``
module docstring).
"""

from __future__ import annotations

import argparse
from contextlib import suppress


def _h_computer_release(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.agents.computer import cmd_computer_release
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_computer_release(home=runtime_of(args).home)


def _h_computer_list(args: argparse.Namespace) -> int:
    from base.paths import chrome_mcp_socket
    from meiva_meta_harness.cli.commands.agents.computer import (
        browser_daemon_available,
        cmd_computer_list,
    )
    from meiva_meta_harness.cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    local_machine: str | None = None
    local_description: str | None = None
    with suppress(OSError, RuntimeError, ValueError):
        local_machine = runtime.host_identity.name()
        local_description = runtime.host_identity.description()

    local_browser_available = False
    with suppress(OSError, RuntimeError, ValueError):
        from base.host.env.port_table import FIXED_PORTS

        local_browser_available = browser_daemon_available(
            chrome_mcp_socket(runtime.home, FIXED_PORTS["browser"])
        )

    return cmd_computer_list(
        home=runtime.home,
        platform_system=runtime.host.platform.system,
        local_machine=local_machine,
        local_description=local_description,
        local_browser_available=local_browser_available,
        json_output=bool(getattr(args, "json", False)),
    )


def add_computer_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # `meiva computer` — discovery and user commands for computer-use targets.
    computer_p = sub.add_parser(
        "computer",
        help="computer-use target discovery and user commands (list, release)",
    )
    computer_sub = computer_p.add_subparsers(dest="computer_cmd", required=True)

    list_p = computer_sub.add_parser(
        "list",
        help="list this machine's computer-use target",
    )
    list_p.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of an aligned table",
    )
    list_p.set_defaults(func=_h_computer_list)

    release_p = computer_sub.add_parser(
        "release",
        help="force-release the screen from its current holder "
        "(user kick; the next FIFO waiter takes over)",
    )
    release_p.set_defaults(func=_h_computer_release)
