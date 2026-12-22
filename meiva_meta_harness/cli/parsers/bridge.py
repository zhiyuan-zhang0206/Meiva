"""`meiva bridge install|wait` parser (settings-free)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from uuid import UUID

from base.host.boundary.options import options


@dataclass(frozen=True)
class _WaitOptions:
    agent_uuid: UUID


def _h_bridge_install(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.bridge import cmd_bridge_install
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_bridge_install(runtime_of(args))


def _h_bridge_wait(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.bridge import cmd_bridge_wait
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_bridge_wait(runtime_of(args), options(args, _WaitOptions).agent_uuid)


def add_bridge_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    bridge_p = sub.add_parser(
        "bridge",
        help="[local] connect this machine's Claude Code, Codex and Antigravity sessions",
    )
    bridge_sub = bridge_p.add_subparsers(dest="bridge_cmd", required=True)

    install_p = bridge_sub.add_parser(
        "install",
        help="install and start this machine's Bridge LaunchAgent (once per machine)",
    )
    install_p.set_defaults(func=_h_bridge_install)

    wait_p = bridge_sub.add_parser(
        "wait",
        help="block until a claimed session has unread Inbox messages, then exit 0",
    )
    _ = wait_p.add_argument("agent_uuid", type=UUID, help="the Agent claim_identity returned")
    wait_p.set_defaults(func=_h_bridge_wait)
