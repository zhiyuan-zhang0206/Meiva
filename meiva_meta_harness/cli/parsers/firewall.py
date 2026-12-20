# meiva:note
# `meiva firewall status|sync` -- the macOS Application Firewall allowlist of THIS host.
#
# Handlers stay thin: each lazy-imports its `cmd_*` implementation from ``meiva_meta_harness.cli.commands`` so
# building the parser never loads Settings (see ``meiva_meta_harness.cli.main`` module docstring).

from __future__ import annotations

import argparse


def _h_firewall_status(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.firewall.firewall_command import cmd_firewall_status
    from meiva_meta_harness.cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    return cmd_firewall_status(
        user_home=runtime.session.user_home,
        machine=runtime.machine,
        host=runtime.host,
    )


def _h_firewall_sync(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.firewall.firewall_command import cmd_firewall_sync
    from meiva_meta_harness.cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    return cmd_firewall_sync(
        user_home=runtime.session.user_home,
        machine=runtime.machine,
        host=runtime.host,
    )


def add_firewall_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    firewall_p = sub.add_parser(
        "firewall",
        help="macOS Application Firewall allowlist manifest (status / sync)",
    )
    firewall_sub = firewall_p.add_subparsers(dest="firewall_cmd", required=True)
    firewall_status_p = firewall_sub.add_parser(
        "status",
        help="audit the host + diff the allowlist manifest against ALF (read-only)",
    )
    firewall_status_p.set_defaults(func=_h_firewall_status)
    firewall_sync_p = firewall_sub.add_parser(
        "sync",
        help="apply the allowlist manifest now (rootless-first repair + prune; "
        "older macOS falls back to sudo -n/manual commands)",
    )
    firewall_sync_p.set_defaults(func=_h_firewall_sync)
