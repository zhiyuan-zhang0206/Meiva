"""`meiva computer` — computer-use daemon discovery and user verbs.

Builder plus its `_h_*` handlers; handlers lazy-import the implementations from
``meiva_meta_harness.cli.commands`` so parser building never loads Settings (see the ``meiva_meta_harness.cli.main``
module docstring).
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress


def _h_computer_release(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.agents.computer import cmd_computer_release
    from meiva_meta_harness.cli.database.runtime import runtime_of

    host = getattr(args, "host", None)
    return cmd_computer_release(
        home=runtime_of(args).home, host=host if isinstance(host, str) else None
    )


def _h_computer_list(args: argparse.Namespace) -> int:
    from base.paths import chrome_mcp_socket
    from meiva_meta_harness.cli.commands.agents.computer import cmd_computer_list
    from meiva_meta_harness.cli.database.runtime import runtime_of
    from meiva_meta_harness.desktop.browser.routing.remote_rpc import call_browser_socket

    runtime = runtime_of(args)
    local_machine: str | None = None
    local_description: str | None = None
    with suppress(OSError, RuntimeError, ValueError):
        local_machine = runtime.machine.name()
        local_description = runtime.machine.description()

    local_browser_available = False
    with suppress(OSError, RuntimeError, ValueError):
        from base.host.env.port_table import FIXED_PORTS

        sock = chrome_mcp_socket(runtime.home, FIXED_PORTS["browser"])
        local_browser_available = (
            asyncio.run(call_browser_socket(sock, {"method": "status"}, timeout_s=1.0)) is True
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
        help="list available local and SSH (ssh://) computer-use targets",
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
    release_p.add_argument(
        "--host",
        default=None,
        help="optional target URI (e.g. meiva://main-mini or ssh://win-desktop); omit for local",
    )
    release_p.set_defaults(func=_h_computer_release)
