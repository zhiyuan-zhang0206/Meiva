"""Fresh-interpreter probes for the CLI entry's import and admission boundaries.

Usage: `child_main_dispatch.py <scenario> [args]`. Every probe asserts what the
interpreter has (not) imported, so this module imports only the standard library
at top level and each scenario imports first-party code itself, in the order it
is checking.
"""

from __future__ import annotations

import importlib.abc
import socket
import sys
from dataclasses import dataclass


def _defer_logging() -> None:
    """A settings-free entry can import the parser before choosing its path."""
    import meiva_meta_harness.cli.main  # noqa: F401  # pyright: ignore[reportUnusedImport]

    assert "base.log" not in sys.modules
    assert "base.config" not in sys.modules
    assert not any(
        name in sys.modules
        for name in (
            "meiva_meta_harness.cli.commands.agents.node_client",
            "meiva_meta_harness.cli.commands.agents.node_questions",
            "meiva_meta_harness.cli.commands.agents.impersonation",
            "meiva_meta_harness.cli.commands.agents.impersonation_relay",
            "meiva_meta_harness.cli.commands.agents.impersonation_adapters",
        )
    )


class _DenyConfig(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path: object = None, target: object = None) -> None:
        if fullname == "base.config":
            raise AssertionError("forbidden early import: " + fullname)


# meiva:note
# What each command's parser must produce, read through `options` so a renamed or retyped flag
# fails here with its name instead of reading `Any` off the namespace. `options` is imported
# inside the scenario: this module checks what a fresh interpreter imports, so nothing
# first-party loads at module import.
@dataclass(frozen=True)
class _AgentAnswer:
    agent_id: int
    answer: list[str]


@dataclass(frozen=True)
class _AgentConfigure:
    agent_id: int
    model: str


def _parse_real_subcommands() -> None:
    """Build the real argparse tree and parse real subcommands without dispatching."""
    from base.host.boundary.options import options
    from meiva_meta_harness.cli.parsers import build_parser

    parser = build_parser()
    answer = options(
        parser.parse_args(["agents", "answer", "7", "--answer", "3=yes"]), _AgentAnswer
    )
    assert answer.agent_id == 7
    assert answer.answer == ["3=yes"]
    configure = options(
        parser.parse_args(["agents", "configure", "7", "--model", "m"]), _AgentConfigure
    )
    assert configure.agent_id == 7
    assert configure.model == "m"
    loaded = {name for name in sys.modules if name.startswith("meiva_meta_harness.cli.commands.")}
    assert loaded == {
        "meiva_meta_harness.cli.commands.agents",
        "meiva_meta_harness.cli.commands.agents.host_parsers",
        "meiva_meta_harness.cli.commands.agents.parsers",
        "meiva_meta_harness.cli.commands.extensions",
        "meiva_meta_harness.cli.commands.extensions.parsers",
        "meiva_meta_harness.cli.commands.extensions.parsers.mcp",
        "meiva_meta_harness.cli.commands.extensions.parsers.skill",
    }, loaded


def _import_boundary(entry: str) -> None:
    """`meiva_meta_harness.cli.commands` is an empty package door and `meiva_meta_harness.cli.parsers` stays Settings-free."""
    sys.meta_path.insert(0, _DenyConfig())
    import meiva_meta_harness.cli.commands

    assert not any(name.startswith("meiva_meta_harness.cli.commands.") for name in sys.modules)
    assert not hasattr(meiva_meta_harness.cli.commands, "__getattr__")
    assert not hasattr(meiva_meta_harness.cli.commands, "__all__")
    if entry == "parser":
        _parse_real_subcommands()
    assert "base.config" not in sys.modules


def _forbid_network() -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("initialization performed a network dial")

    socket.socket.connect = no_network  # pyright: ignore[reportAttributeAccessIssue]
    socket.create_connection = no_network  # pyright: ignore[reportAttributeAccessIssue]


def _help_admission() -> None:
    """Help exits before the configuration chain is imported."""
    from meiva_meta_harness.cli import main

    try:
        main.main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("help must exit")
    assert "base.config" not in sys.modules


if __name__ == "__main__":
    if sys.argv[1] == "defer_logging":
        _defer_logging()
    elif sys.argv[1] == "import_boundary":
        _import_boundary(sys.argv[2])
    elif sys.argv[1] == "help_admission":
        _help_admission()
    else:
        raise SystemExit(f"unknown scenario {sys.argv[1]!r}")
