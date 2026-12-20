from __future__ import annotations

import argparse


def _h_harness_verify_sessions(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.harness import cmd_harness_verify_sessions
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_harness_verify_sessions(home=runtime_of(args).home)


def _h_harness_status(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.harness import cmd_harness_status
    from meiva_meta_harness.cli.database.runtime import runtime_of
    from meiva_meta_harness.domain.birth.harness import probe_local_harnesses

    runtime = runtime_of(args)
    return cmd_harness_status(
        probe_local_harnesses(
            user_home=runtime.session.user_home,
            now=runtime.clock.now(),
            environ=runtime.host.environ,
        )
    )


def add_harness_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    harness_p = sub.add_parser(
        "harness",
        help="[local] inspect provider harnesses",
    )
    harness_sub = harness_p.add_subparsers(dest="harness_cmd", required=True)

    verify_p = harness_sub.add_parser(
        "verify-sessions",
        help="fail while a session record of this home is in a layout the code cannot read",
    )
    verify_p.set_defaults(func=_h_harness_verify_sessions)

    status_p = harness_sub.add_parser(
        "status", help="probe local harness installations, login and model availability"
    )
    status_p.set_defaults(func=_h_harness_status)
