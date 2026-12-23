"""`meiva mcp` + `meiva memory` — MCP server management and memory-pool provisioning.

Builders plus their `_h_*` handlers. Handlers lazy-import their `cmd_*`
implementation from ``meiva_meta_harness.cli.commands`` so parser building never loads Settings (see
``meiva_meta_harness.cli.main`` module docstring)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from base.host.boundary.options import options


@dataclass(frozen=True)
class _McpName:
    name: str


@dataclass(frozen=True)
class _McpAddOptions:
    name: str
    json: str | None
    command: str | None
    arg: Sequence[str]
    env: Sequence[str]


def _h_mcp_add(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.mcp import cmd_mcp_add
    from meiva_meta_harness.cli.database.runtime import runtime_of

    opts = options(args, _McpAddOptions)
    if opts.command is None and (opts.arg or opts.env):
        print(
            "meiva: --arg/--env belong to --command; pass --command or drop them",
            file=sys.stderr,
        )
        return 2
    return cmd_mcp_add(
        name=opts.name,
        json_spec=opts.json,
        command=opts.command,
        args=list(opts.arg),
        env_pairs=list(opts.env),
        home=runtime_of(args).home,
    )


def _h_mcp_list(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.mcp import cmd_mcp_list
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_mcp_list(home=runtime_of(args).home)


def _h_mcp_remove(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.mcp import cmd_mcp_remove
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_mcp_remove(name=options(args, _McpName).name, home=runtime_of(args).home)


def _h_mcp_enable(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.mcp import cmd_mcp_enable
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_mcp_enable(name=options(args, _McpName).name, home=runtime_of(args).home)


def _h_mcp_disable(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.mcp import cmd_mcp_disable
    from meiva_meta_harness.cli.database.runtime import runtime_of

    return cmd_mcp_disable(name=options(args, _McpName).name, home=runtime_of(args).home)


@dataclass(frozen=True)
class _MemoryInitOptions:
    remote: str
    keep_local: bool


# meiva:note
# The pool's provisioning choice is the user's, stated on the command line: `--keep-local`
# for a pool that never leaves this machine, `--remote` for the git remote a new remote-backed
# pool pushes to. Neither reads the environment or the home's `.env`.
def h_memory_init(args: argparse.Namespace) -> int:
    from meiva_meta_harness.cli.commands.extensions.memory import cmd_memory_init
    from meiva_meta_harness.cli.commands.extensions.memory_setup import MemoryInitFacts
    from meiva_meta_harness.cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    chosen = options(args, _MemoryInitOptions)
    facts = MemoryInitFacts(
        home=runtime.home, memory_keep_local=chosen.keep_local, memory_remote=chosen.remote
    )
    return cmd_memory_init(host_identity=runtime.host_identity, facts=facts)


def _server_object_json(value: str) -> str:
    """Argparse type for `mcp add --json`: reject a non-object spec before any command runs."""
    try:
        is_object = isinstance(json.loads(value), dict)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid server JSON: {exc}") from exc
    if not is_object:
        raise argparse.ArgumentTypeError("server spec must be a JSON object")
    return value


def _env_pair(value: str) -> str:
    """Argparse type for repeated `--env KEY=VALUE`."""
    if "=" not in value:
        raise argparse.ArgumentTypeError(f"expects KEY=VALUE, got {value!r}")
    return value


def add_mcp_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # `meiva mcp` — manage MCP servers: edit the machine config ($MEIVA_HOME/mcp.json, the
    # cross-vendor `mcpServers` shape Claude Code / Codex also consume) and toggle servers.
    mcp_p = sub.add_parser("mcp", help="manage MCP servers")
    mcp_sub = mcp_p.add_subparsers(dest="mcp_cmd", required=True)

    mcp_add_p = mcp_sub.add_parser(
        "add",
        help="add/replace an MCP server (paste --json '<spec>' from a vendor README, "
        "or build it from --command/--arg/--env)",
    )
    mcp_add_p.add_argument("name", help="server name (key under mcpServers)")
    spec_source = mcp_add_p.add_mutually_exclusive_group(required=True)
    spec_source.add_argument(
        "--json",
        type=_server_object_json,
        help='server object as JSON, e.g. \'{"command": "npx", ...}\'',
    )
    spec_source.add_argument("--command", help="stdio server command (alternative to --json)")
    mcp_add_p.add_argument(
        "--arg", action="append", default=[], help="argument for --command (repeatable)"
    )
    mcp_add_p.add_argument(
        "--env",
        action="append",
        default=[],
        type=_env_pair,
        help="KEY=VALUE env var for --command (repeatable)",
    )
    mcp_add_p.set_defaults(func=_h_mcp_add)

    mcp_list_p = mcp_sub.add_parser("list", help="list the merged MCP server set")
    mcp_list_p.set_defaults(func=_h_mcp_list)

    mcp_remove_p = mcp_sub.add_parser("remove", help="remove a machine-config MCP server")
    mcp_remove_p.add_argument("name", help="server name to remove")
    mcp_remove_p.set_defaults(func=_h_mcp_remove)

    mcp_enable_p = mcp_sub.add_parser("enable", help="enable an MCP server on this machine")
    mcp_enable_p.add_argument("name", help="server name to enable")
    mcp_enable_p.set_defaults(func=_h_mcp_enable)

    mcp_disable_p = mcp_sub.add_parser("disable", help="disable an MCP server on this machine")
    mcp_disable_p.add_argument("name", help="server name to disable")
    mcp_disable_p.set_defaults(func=_h_mcp_disable)


def add_memory_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """`meiva memory` — memory pool provisioning.

    init          Initialize the memory pool and plugin-owned templates
    """
    memory_p = sub.add_parser("memory", help="memory pool provisioning")
    memory_sub = memory_p.add_subparsers(dest="memory_cmd", required=True)

    init_p = memory_sub.add_parser("init", help="initialize memory pool resources")
    source = init_p.add_mutually_exclusive_group()
    source.add_argument(
        "--remote",
        default="",
        metavar="GIT_URL",
        help="git remote a new remote-backed pool pushes to (required to create one)",
    )
    source.add_argument(
        "--keep-local",
        action="store_true",
        help="keep the pool on this machine only: no remote, no push or pull",
    )
    init_p.set_defaults(func=h_memory_init)
