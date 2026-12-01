from __future__ import annotations

import argparse
from dataclasses import dataclass

from base.host.boundary.options import options


@dataclass(frozen=True)
class _ExecOptions:
    file: str | None
    handle: str | None
    agent_id: int | None
    session_id: str | None


def _h_harness_exec(args: argparse.Namespace) -> int:
    from cli.commands.harness import cmd_harness_exec
    from cli.database.runtime import runtime_of

    opts = options(args, _ExecOptions)
    runtime = runtime_of(args)
    return cmd_harness_exec(
        file=opts.file,
        handle=opts.handle
        if opts.handle is not None
        else runtime.host.environ.get("MEIVA_HARNESS_HANDLE"),
        agent_id=opts.agent_id,
        session_id=opts.session_id,
        stdin=runtime.terminal.stdin,
    )


def _h_harness_verify_sessions(args: argparse.Namespace) -> int:
    from cli.commands.harness import cmd_harness_verify_sessions
    from cli.database.runtime import runtime_of

    return cmd_harness_verify_sessions(home=runtime_of(args).home)


def _h_harness_status(args: argparse.Namespace) -> int:
    from base.agents.birth.harness import probe_local_harnesses
    from cli.commands.harness import cmd_harness_status
    from cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    return cmd_harness_status(
        probe_local_harnesses(
            home=runtime.session.user_home, now=runtime.clock.now(), environ=runtime.host.environ
        )
    )


def add_harness_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    harness_p = sub.add_parser(
        "harness",
        help="[local] inspect provider harnesses or use a harness attachment",
    )
    harness_sub = harness_p.add_subparsers(dest="harness_cmd", required=True)

    exec_p = harness_sub.add_parser(
        "exec",
        help="attach the harness identity, then run one Python file in this process",
    )
    exec_p.add_argument(
        "--file",
        default=None,
        help="Python file to run; '-' or omitted reads standard input",
    )
    exec_p.add_argument(
        "--handle",
        default=None,
        help="harness handle; defaults to $MEIVA_HARNESS_HANDLE from the bridge",
    )
    exec_p.add_argument(
        "--agent-id",
        type=int,
        default=None,
        help="expected agent id; refuses a handle issued for another agent",
    )
    exec_p.add_argument(
        "--session-id",
        default=None,
        help="expected provider session id; refuses a handle issued for another session",
    )
    exec_p.set_defaults(func=_h_harness_exec)

    verify_p = harness_sub.add_parser(
        "verify-sessions",
        help="fail while a session record of this home is in a layout the code cannot read",
    )
    verify_p.set_defaults(func=_h_harness_verify_sessions)

    status_p = harness_sub.add_parser(
        "status", help="probe local harness installations, login and model availability"
    )
    status_p.set_defaults(func=_h_harness_status)
