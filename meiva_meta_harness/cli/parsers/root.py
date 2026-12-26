"""`meiva root install|status|uninstall` parser (settings-free)."""

from __future__ import annotations

import argparse
from pathlib import Path


def _h_root_install(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.root import cmd_root_install
    from meiva_meta_harness.cli.database.runtime import runtime_of

    python_bin: Path | None = getattr(args, "python", None)
    allow_non_aqua = bool(getattr(args, "allow_non_aqua", False))
    return cmd_root_install(
        runtime_of(args),
        python_bin=python_bin,
        allow_non_aqua=allow_non_aqua,
    )


def _h_root_status(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.root import cmd_root_status
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_root_status(runtime_of(args), as_json=bool(getattr(args, "as_json", False)))


def _h_root_uninstall(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.root import cmd_root_uninstall
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_root_uninstall(runtime_of(args))


def add_root_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    root_p = sub.add_parser(
        "root",
        help="install, inspect, or remove the resident meiva-root supervisor",
    )
    root_sub = root_p.add_subparsers(dest="root_cmd", required=True)

    install_p = root_sub.add_parser(
        "install",
        help="install and start meiva-root (Aqua GUI session on macOS, systemd --user on Linux)",
    )
    _ = install_p.add_argument(
        "--python",
        type=Path,
        default=None,
        help=(
            "Python interpreter for meiva-root "
            "(overrides staged <host_home>/current/rust-bin/meiva-host-root)"
        ),
    )
    _ = install_p.add_argument(
        "--allow-non-aqua",
        action="store_true",
        default=False,
        help="override the macOS Aqua GUI session guard (for automated tests only)",
    )
    install_p.set_defaults(func=_h_root_install)

    status_p = root_sub.add_parser(
        "status",
        help="inspect the resident meiva-root supervisor state and live HTTP status",
    )
    _ = status_p.add_argument("--json", action="store_true", dest="as_json", default=False)
    status_p.set_defaults(func=_h_root_status)

    uninstall_p = root_sub.add_parser(
        "uninstall",
        help="remove the resident meiva-root supervisor unit",
    )
    uninstall_p.set_defaults(func=_h_root_uninstall)
