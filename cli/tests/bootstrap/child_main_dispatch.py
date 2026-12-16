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

from base.host.exit_codes import hard_exit


def _defer_logging() -> None:
    """A settings-free entry can import the parser before choosing its path."""
    import cli.main  # noqa: F401  # pyright: ignore[reportUnusedImport]

    assert "base.log" not in sys.modules
    assert "base.config" not in sys.modules
    assert not any(
        name in sys.modules
        for name in (
            "cli.commands.agents.control",
            "cli.commands.agents.questions",
            "cli.commands.agents.timeline",
            "cli.commands.agents.impersonation",
            "cli.commands.agents.impersonation_relay",
            "cli.commands.agents.impersonation_adapters",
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
class _AgentRestart:
    agent_id: int
    config: str


@dataclass(frozen=True)
class _QuestionsList:
    agent: int


def _parse_real_subcommands() -> None:
    """Build the real argparse tree and parse real subcommands without dispatching."""
    from base.host.boundary.options import options
    from cli.parsers import build_parser

    parser = build_parser()
    restart = options(
        parser.parse_args(["agents", "restart", "7", "--config", "{}", "-m", "restarting"]),
        _AgentRestart,
    )
    assert restart.agent_id == 7
    assert restart.config == "{}"
    questions = options(parser.parse_args(["questions", "list", "--agent", "7"]), _QuestionsList)
    assert questions.agent == 7
    loaded = {name for name in sys.modules if name.startswith("cli.commands.")}
    assert loaded == {
        "cli.commands.agents",
        "cli.commands.agents.host_parsers",
        "cli.commands.agents.parsers",
        "cli.commands.extensions",
        "cli.commands.extensions.parsers",
        "cli.commands.extensions.parsers.mcp",
        "cli.commands.extensions.parsers.packages",
        "cli.commands.extensions.parsers.plugins",
    }, loaded


def _import_boundary(entry: str) -> None:
    """`cli.commands` is an empty package door and `cli.parsers` stays Settings-free."""
    sys.meta_path.insert(0, _DenyConfig())
    import cli.commands

    assert not any(name.startswith("cli.commands.") for name in sys.modules)
    assert not hasattr(cli.commands, "__getattr__")
    assert not hasattr(cli.commands, "__all__")
    if entry == "parser":
        _parse_real_subcommands()
    assert "base.config" not in sys.modules


def _forbid_network() -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("initialization performed a network dial")

    socket.socket.connect = no_network  # pyright: ignore[reportAttributeAccessIssue]
    socket.create_connection = no_network  # pyright: ignore[reportAttributeAccessIssue]


def _help_admission() -> None:
    """Help preserves the service database gate and the operator handle's admission."""
    from cli import main

    try:
        main.main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("help must exit")
    assert "base.config" not in sys.modules
    from base.cluster.dataplane.direct_url import ClusterDirectUrl
    from base.db import Database
    from base.db.code_version_gate import ProcessDbGate
    from base.db.config import DbConfig
    from base.paths.home import resolve_meiva_home
    from cli.database import open_operator_database, operator_database_factory
    from cli.database.runtime import CommandRuntime

    command = CommandRuntime.create(resolve_meiva_home().resolve())

    def unavailable() -> int:
        raise AssertionError("help and operator admission must not read a Git version")

    service = ProcessDbGate(version=unavailable, process="service", end_process=hard_exit)
    assert service.checks_minimum() is True
    seen: list[ProcessDbGate] = []

    def open_database(
        config: DbConfig, gate: ProcessDbGate, direct_url: ClusterDirectUrl
    ) -> Database:
        assert direct_url.local_host == command.machine.host
        assert gate.application_name() == "meiva:cli"
        assert gate.checks_minimum() is False
        seen.append(gate)
        return open_operator_database(config, gate, direct_url)

    factory = operator_database_factory(
        local_host=command.machine.host,
        home=command.home,
        open_database=open_database,
    )
    assert not seen
    factory()
    factory()
    assert len(seen) == 2 and seen[0] is seen[1]
    assert service.checks_minimum() is True


if __name__ == "__main__":
    if sys.argv[1] == "defer_logging":
        _defer_logging()
    elif sys.argv[1] == "import_boundary":
        _import_boundary(sys.argv[2])
    elif sys.argv[1] == "help_admission":
        _help_admission()
    else:
        raise SystemExit(f"unknown scenario {sys.argv[1]!r}")
