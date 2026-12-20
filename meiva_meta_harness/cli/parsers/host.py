from __future__ import annotations

import argparse


def _h_start(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_lifecycle
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_host_lifecycle(runtime_of(args), start=True)


def _h_stop(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.host_lifecycle import cmd_host_lifecycle
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_host_lifecycle(runtime_of(args), start=False)


def add_host_lifecycle_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    start = sub.add_parser("start", help="start this machine's Agent Host and check its health")
    start.set_defaults(func=_h_start)
    stop = sub.add_parser("stop", help="stop this machine's Agent Host and wait for it to exit")
    stop.set_defaults(func=_h_stop)
