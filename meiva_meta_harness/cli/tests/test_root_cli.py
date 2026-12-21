from __future__ import annotations

import argparse

from meiva_meta_harness.cli.parsers import build_parser, command_options


class _RootParsedArgs(argparse.Namespace):
    cmd: str
    root_cmd: str
    allow_non_aqua: bool
    as_json: bool


def test_root_subcommands_are_registered() -> None:
    options = command_options()
    assert ("meiva", "root", "install") in options
    assert "--python" in options[("meiva", "root", "install")]
    assert "--allow-non-aqua" in options[("meiva", "root", "install")]
    assert "--json" in options[("meiva", "root", "status")]
    assert ("meiva", "root", "uninstall") in options

    parser = build_parser()
    install_args = _RootParsedArgs()
    _ = parser.parse_args(["root", "install", "--allow-non-aqua"], namespace=install_args)
    assert install_args.cmd == "root"
    assert install_args.root_cmd == "install"
    assert install_args.allow_non_aqua is True

    status_args = _RootParsedArgs()
    _ = parser.parse_args(["root", "status", "--json"], namespace=status_args)
    assert status_args.cmd == "root"
    assert status_args.root_cmd == "status"
    assert status_args.as_json is True

    uninstall_args = _RootParsedArgs()
    _ = parser.parse_args(["root", "uninstall"], namespace=uninstall_args)
    assert uninstall_args.cmd == "root"
    assert uninstall_args.root_cmd == "uninstall"
