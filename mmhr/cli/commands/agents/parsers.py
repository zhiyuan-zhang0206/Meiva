# meiva:note
# `meiva agents` — reading and messaging agents through the Node gateway, and the local Agent
# Host's runtime verbs.
#
# `ls`, `path`, `timeline`, `send`, `label`, `hide`, `unhide`, `nest`, `questions`, `answer` and
# `fleet-activity` are clients of this machine's Host gateway /api/agents and /api/fleet/activity
# surfaces, found from the local Node home's token (`node_connection`). `configure` talks to the
# local Agent Host (`host_parsers`). Handlers lazy-import their implementation so parser building
# never loads Settings (see ``mmhr.cli.main`` module docstring).


from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from base.host.boundary.options import raw
from mmhr.host.host_bootstrap import LocalHostConnection


def _integer_or_uuid(value: str) -> int | UUID:
    try:
        return int(value)
    except ValueError:
        try:
            agent = UUID(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("expected an integer agent ID or UUIDv7") from exc
    if agent.version != 7:
        raise argparse.ArgumentTypeError("expected an agent UUIDv7")
    return agent


_NODE_COMMANDS = {
    "ls",
    "path",
    "send",
    "label",
    "hide",
    "unhide",
    "nest",
    "timeline",
    "questions",
    "answer",
    "fleet-activity",
}
# The `meiva agents` verbs that speak to the local Agent Host through its `--host-config`.
_HOST_COMMANDS = {"configure", "transfer"}


# meiva:note
# The Node connection of a command the Node gateway serves: the `meiva agents` Node verbs and every
# `meiva schedules` verb. a local-host verb gets the Agent Host's config instead.
def node_connection(
    argv: list[str], env: Mapping[str, str], *, user_home: Path
) -> tuple[list[str], LocalHostConnection | None] | None:
    if len(argv) < 2 or argv[0] not in {"agents", "schedules"}:
        return None
    if argv[0] == "agents" and argv[1] in _HOST_COMMANDS:
        from mmhr.cli.commands.agents.node_client import runtime_arguments

        return runtime_arguments(argv, env, user_home=user_home), None
    if argv[0] == "agents" and argv[1] not in _NODE_COMMANDS:
        return None
    from mmhr.cli.commands.agents.node_client import discover_node_connection

    connection = discover_node_connection(env, user_home=user_home)
    return None if connection is None else (argv, connection)


# meiva:note
# Bind the Node connection to a parsed Node command (`meiva agents` but its local-host verbs, and
# `meiva schedules`). The Node gateway is the only server of these verbs, so a command with no
# connection is a usage error that says where the local host is looked for.
def select_node_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    node_connection: LocalHostConnection | None,
) -> None:
    command = raw(args, "cmd")
    if command == "agents" and raw(args, "agents_cmd") in _HOST_COMMANDS:
        return
    if command not in {"agents", "schedules"}:
        return
    if node_connection is None:
        parser.error(
            f"meiva {command} needs this machine's host: set MEIVA_NODE_HOME to a host home "
            "with its local token file"
        )
    args.node_connection = node_connection


# meiva:note
# Argparse type for client operation keys: reject a key the wire contract cannot carry
# before anything is sent.
def _validated_operation_key(value: str) -> str:
    from base.api_contracts.runtime.execution.idempotency import validate_idempotency_key

    try:
        return validate_idempotency_key(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _h_node(args: argparse.Namespace) -> int:
    from mmhr.cli.commands.agents.node_client import run_node_command

    return run_node_command(args)


def _add_timeline_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("timeline", help="read an agent's recent conversation")
    parser.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    parser.add_argument("--limit", type=int, default=None, help="entries to read")
    parser.add_argument("--after", help="opaque timeline cursor from a prior page")
    parser.set_defaults(func=_h_node)


def _add_list_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("ls", help="list every agent the host serves, whatever its harness")
    parser.add_argument("--query", default="", help="search aliases, UUIDs, nodes and harnesses")
    parser.add_argument("--limit", type=int, default=None, help="rows to print (default: all)")
    parser.set_defaults(func=_h_node)


def _add_path_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("path", help="print the workspace of an agent on this host")
    _ = parser.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    parser.set_defaults(func=_h_node)


def _add_send_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("send", help="deliver a chat message from the user")
    parser.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    parser.add_argument("content", help="message text")
    parser.add_argument(
        "--source",
        default="user",
        choices=("user",),
        help="provenance of the message; the host takes user chat only (default: user)",
    )
    parser.add_argument(
        "--queue",
        action="store_true",
        help="only enqueue, waiting for the next steer or turn end (default: steer flushes pending)",
    )
    operation = parser.add_mutually_exclusive_group()
    _ = operation.add_argument(
        "--client-message-id",
        default=None,
        type=_validated_operation_key,
        help="the operation key of an earlier send: repeating it with the same target and text "
        "reports the original delivery instead of sending twice",
    )
    _ = operation.add_argument(
        "--new-operation",
        action="store_true",
        help="create a new message operation and print its retry key before submission",
    )
    parser.set_defaults(func=_h_node)


def _add_nest_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "nest",
        help="put an agent under another in the agent tree, or take the nesting off",
    )
    parser.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    choice = parser.add_mutually_exclusive_group(required=True)
    _ = choice.add_argument(
        "--under",
        type=_integer_or_uuid,
        metavar="AGENT",
        help="the agent to put it under: alias or UUID",
    )
    _ = choice.add_argument(
        "--unnest",
        action="store_true",
        help="take the nesting off: back to where the agent was born",
    )
    parser.set_defaults(func=_h_node)


def _add_label_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "label",
        help="set the label an agent shows in `ls` and the web roster; the last write wins",
    )
    parser.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    parser.add_argument("text", help='the new label; "" clears it')
    parser.set_defaults(func=_h_node)


def _add_visibility_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for verb, summary in (
        ("hide", "hide one or more agents from the user chat list"),
        ("unhide", "show one or more hidden agents in the user chat list"),
    ):
        parser = sub.add_parser(verb, help=summary)
        parser.add_argument(
            "agent_ids",
            nargs="+",
            metavar="ID",
            type=_integer_or_uuid,
            help="agent alias or UUID",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            default=False,
            help="print machine-readable JSON",
        )
        parser.set_defaults(func=_h_node)


def _add_fleet_activity_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "fleet-activity",
        help="read user messages, spawns, turns, usage, and failure samples across the cluster",
    )
    _ = parser.add_argument(
        "--since",
        default=None,
        help="ISO-8601 timestamp lower bound (exclusive) for every host without --since-host",
    )
    _ = parser.add_argument(
        "--since-host",
        action="append",
        default=None,
        metavar="HOST=ISO",
        help="per-host ISO-8601 lower bound (exclusive), overriding --since (repeatable)",
    )
    _ = parser.add_argument(
        "--exclude-agent",
        action="append",
        default=None,
        metavar="UUID",
        help="agent UUIDv7 excluded from counts, messages, and samples (repeatable)",
    )
    _ = parser.add_argument(
        "--no-messages",
        action="store_true",
        default=False,
        help="aggregate metrics without returning message text bodies",
    )
    _ = parser.add_argument(
        "--limit-per-host",
        type=int,
        default=5000,
        help="maximum user messages returned per host (default: 5000)",
    )
    _ = parser.add_argument(
        "--top-agents",
        type=int,
        default=20,
        help="maximum top agent summaries returned (default: 20)",
    )
    _ = parser.add_argument(
        "--failed-turns",
        type=int,
        default=20,
        help="maximum failed or interrupted turn samples returned (default: 20)",
    )
    _ = parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=False,
        help="print machine-readable JSON",
    )
    parser.set_defaults(func=_h_node)


def _add_questions_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    listing = sub.add_parser("questions", help="one agent's open questions (meiva.ui.ask)")
    listing.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    listing.set_defaults(func=_h_node)

    answer = sub.add_parser(
        "answer", help="settle every open question of one agent: answer or skip each"
    )
    answer.add_argument("agent_id", type=_integer_or_uuid, help="agent alias or UUID")
    answer.add_argument(
        "--answer",
        action="append",
        metavar="ID=TEXT",
        help="answer one question with a numbered reply (repeatable)",
    )
    answer.add_argument(
        "--skip", type=int, action="append", metavar="ID", help="skip one question (repeatable)"
    )
    answer.add_argument(
        "--skip-all", action="store_true", help="skip every open question without an answer"
    )
    answer.add_argument(
        "--operation-key",
        default=None,
        type=_validated_operation_key,
        help="the key of an earlier submission, to retry it; a new one is printed otherwise",
    )
    answer.set_defaults(func=_h_node)


# meiva:note
# `meiva agents` — read, message and answer agents through the Node gateway; reconfigure the local
# Agent Host. Handlers defer runtime imports so `meiva --help` builds the parser without a
# configured .env.
def add_agents_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agents_p = sub.add_parser(
        "agents",
        help="read and message agents: ls / path / timeline / send / label / hide / unhide / nest / "
        "questions / answer / fleet-activity / configure",
        allow_abbrev=False,
    )
    agents_sub = agents_p.add_subparsers(dest="agents_cmd", required=True)

    _add_list_parser(agents_sub)
    _add_path_parser(agents_sub)
    _add_timeline_parser(agents_sub)
    _add_send_parser(agents_sub)
    _add_label_parser(agents_sub)
    _add_visibility_parsers(agents_sub)
    _add_nest_parser(agents_sub)
    _add_questions_parsers(agents_sub)
    _add_fleet_activity_parser(agents_sub)

    from mmhr.cli.commands.agents.host_parsers import add_host_parsers

    add_host_parsers(agents_sub, integer_or_uuid=_integer_or_uuid)
