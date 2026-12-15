# meiva:note
# `meiva agents` + `meiva questions` — agent lifecycle and the notification queue.
#
# Thin clients over the gateway's /api/agents + /api/questions surfaces: builders
# plus their `_h_*` handlers. Handlers lazy-import their `cmd_*` implementation
# from ``cli.commands.agents.control`` / ``cli.commands.agents.questions`` so parser building
# never loads Settings (see ``cli.main`` module docstring).


from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.host.boundary.options import options, raw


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


_NODE_COMMANDS = {"ls", "send", "timeline"}


def node_connection(
    argv: list[str], env: Mapping[str, str], *, user_home: Path
) -> tuple[list[str], Path | None] | None:
    if len(argv) < 2 or argv[0] != "agents":
        return None
    if argv[1].partition("=")[0] == "--node-config":
        return argv, None
    if argv[1] == "configure":
        from cli.commands.agents.node_client import runtime_arguments

        return runtime_arguments(argv, env, user_home=user_home), None
    if argv[1] not in _NODE_COMMANDS:
        return None
    from cli.commands.agents.node_client import discover_node_connection

    return discover_node_connection(argv, env, user_home=user_home)


def select_agent_mode(
    parser: argparse.ArgumentParser, args: argparse.Namespace, *, node_token_file: Path | None
) -> None:
    if raw(args, "cmd") == "agents":
        from cli.commands.agents.node_client import select_agent_mode as select_node_mode

        select_node_mode(parser, args, node_token_file=node_token_file, commands=_NODE_COMMANDS)


def _validated_source(value: str) -> str:
    """Argparse type for `--source`: reject an unknown source before any command runs."""
    from base.agents.messages.envelope import validate_source

    try:
        validate_source(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def _validated_config_json(value: str) -> str:
    """Argparse type for `--config`: reject a non-object overlay before any command runs."""
    try:
        is_object = isinstance(json.loads(value), dict)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid config JSON: {exc}") from exc
    if not is_object:
        raise argparse.ArgumentTypeError("config must be a JSON object")
    return value


# meiva:note
# Argparse type for client operation keys: reject a key the wire contract cannot carry
# before anything is sent.
def _validated_operation_key(value: str) -> str:
    from base.api_contracts.idempotency import validate_idempotency_key

    try:
        return validate_idempotency_key(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _nonblank(flag: str, value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise argparse.ArgumentTypeError(f"{flag} cannot be empty")
    return stripped


# meiva:note
# Argparse type for `--message`: reject empty or whitespace-only explanations.
def _nonblank_message(value: str) -> str:
    return _nonblank("--message", value)


# meiva:note
# Argparse type for `--to`: reject empty or whitespace-only target machine names.
def _nonblank_machine(value: str) -> str:
    return _nonblank("--to", value)


@dataclass(frozen=True)
class _AgentId:
    agent_id: int


@dataclass(frozen=True)
class _LsOptions:
    display_to_user: bool | None
    query: str
    before_id: int | None
    limit: int


@dataclass(frozen=True)
class _TimelineOptions:
    agent_id: int
    limit: int | None
    before_seq: str | None
    epoch: Literal["previous"] | None


@dataclass(frozen=True)
class _GetOptions:
    agent_id: int
    json: bool


@dataclass(frozen=True)
class _InboxOptions:
    agent_id: int
    status: str | None
    kind: str | None
    source: str | None
    hours: float | None
    limit: int | None
    full: bool
    json: bool


@dataclass(frozen=True)
class _SendOptions:
    agent_id: int
    content: str
    source: str | None
    tail_file: str | None
    completion: bool
    client_message_id: str | None


@dataclass(frozen=True)
class _RestartOptions:
    agent_id: int
    config: str | None
    source: str | None
    message: str | None
    at: str | None
    at_turn_end: bool
    scheduled_attempt: bool


@dataclass(frozen=True)
class _LifecycleOptions:
    agent_id: int
    source: str | None
    message: str | None


@dataclass(frozen=True)
class _TransferOptions:
    agent_id: int
    to_machine: str
    operation_key: str | None
    source: str | None
    message: str | None
    at: str | None
    scheduled_attempt: bool


@dataclass(frozen=True)
class _RepairHistoryOptions:
    agent_id: int
    from_machine: str
    dry_run: bool


@dataclass(frozen=True)
class _QuestionsListOptions:
    agent: int | None


@dataclass(frozen=True)
class _QuestionsAnswerOptions:
    agent: int
    answer: list[str] | None
    skip: list[int] | None


@dataclass(frozen=True)
class _QuestionsSkipOptions:
    agent: int
    force: bool


def _h_agents_ls(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import cmd_agents_ls
    from cli.database.runtime import runtime_of

    opts = options(args, _LsOptions)
    return cmd_agents_ls(
        gateway_access_from_boot(runtime_of(args).config),
        display_to_user=opts.display_to_user,
        query=opts.query,
        before_id=opts.before_id,
        limit=opts.limit,
    )


def _h_agents_timeline(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.timeline import cmd_agents_timeline
    from cli.database.runtime import runtime_of

    opts = options(args, _TimelineOptions)
    return cmd_agents_timeline(
        gateway_access_from_boot(runtime_of(args).config),
        opts.agent_id,
        opts.limit,
        opts.before_seq,
        epoch=opts.epoch,
    )


def _h_agents_get(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.observe import cmd_agents_get
    from cli.database.runtime import runtime_of

    opts = options(args, _GetOptions)
    return cmd_agents_get(
        gateway_access_from_boot(runtime_of(args).config), opts.agent_id, as_json=opts.json
    )


def _h_agents_inbox(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.observe import InboxFilter, cmd_agents_inbox
    from cli.database.runtime import runtime_of

    opts = options(args, _InboxOptions)
    flt = InboxFilter(
        status=opts.status,
        kind=opts.kind,
        source=opts.source,
        hours=opts.hours,
        limit=opts.limit,
        full=opts.full,
    )
    return cmd_agents_inbox(
        gateway_access_from_boot(runtime_of(args).config), opts.agent_id, flt, as_json=opts.json
    )


def h_agents_send(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import ProvenanceError, cmd_agents_send
    from cli.database.runtime import runtime_of

    opts = options(args, _SendOptions)
    if getattr(args, "new_operation", False) is True:
        print("meiva: --new-operation requires a Node connection", file=sys.stderr)
        return 2
    runtime = runtime_of(args)
    try:
        return cmd_agents_send(
            gateway_access_from_boot(runtime.config),
            opts.agent_id,
            opts.content,
            opts.source,
            opts.tail_file,
            completion=opts.completion,
            idempotency_key=runtime.new_id(),
            client_message_id=opts.client_message_id,
        )
    except ProvenanceError as exc:
        print(f"meiva: {exc}", file=sys.stderr)
        return 2


def _h_agents_interrupt(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import ProvenanceError, cmd_agents_interrupt
    from cli.database.runtime import runtime_of

    opts = options(args, _LifecycleOptions)
    if opts.message is None:
        raise ValueError("interrupt requires a message")
    try:
        return cmd_agents_interrupt(
            gateway_access_from_boot(runtime_of(args).config),
            opts.agent_id,
            message=opts.message,
            source=opts.source,
        )
    except ProvenanceError as exc:
        print(f"meiva: {exc}", file=sys.stderr)
        return 2


def _h_agents_compact(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import cmd_agents_compact
    from cli.database.runtime import runtime_of

    return cmd_agents_compact(
        gateway_access_from_boot(runtime_of(args).config), options(args, _AgentId).agent_id
    )


def _h_agents_restart(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from base.host.env.agent_env import AGENT_ID_ENV
    from cli.commands.agents.control import ProvenanceError, cmd_agents_restart
    from cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    opts = options(args, _RestartOptions)
    env = runtime.host.environ
    try:
        return cmd_agents_restart(
            gateway_access_from_boot(runtime.config),
            opts.agent_id,
            opts.config,
            source=opts.source,
            message=opts.message,
            at=opts.at,
            at_turn_end=opts.at_turn_end,
            caller_agent_id=None if env.get("MEIVA_SCHEDULE_ID") else env.get(AGENT_ID_ENV),
            scheduled_attempt=opts.scheduled_attempt,
        )
    except ProvenanceError as exc:
        print(f"meiva: {exc}", file=sys.stderr)
        return 2


# meiva:note
# Dispatch `meiva agents transfer` and translate provenance failures to exit code 2.
def _h_agents_transfer(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import ProvenanceError, cmd_agents_transfer
    from cli.database.runtime import runtime_of

    opts = options(args, _TransferOptions)
    runtime = runtime_of(args)
    key = opts.operation_key
    if key is None:
        schedule_id = runtime.host.environ.get("MEIVA_SCHEDULE_ID", "")
        if opts.scheduled_attempt and schedule_id.isascii() and schedule_id.isdecimal():
            key = f"legacy-transfer-schedule:{schedule_id}"
        else:
            print("meiva: agents transfer requires --operation-key KEY", file=sys.stderr)
            return 2
    try:
        return cmd_agents_transfer(
            gateway_access_from_boot(runtime.config),
            opts.agent_id,
            to_machine=opts.to_machine,
            operation_key=key,
            source=opts.source,
            message=opts.message,
            at=opts.at,
            scheduled_attempt=opts.scheduled_attempt,
        )
    except ProvenanceError as exc:
        print(f"meiva: {exc}", file=sys.stderr)
        return 2


def _h_agents_repair_history(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import cmd_agents_repair_history
    from cli.database.runtime import runtime_of

    opts = options(args, _RepairHistoryOptions)
    return cmd_agents_repair_history(
        gateway_access_from_boot(runtime_of(args).config),
        opts.agent_id,
        from_machine=opts.from_machine,
        dry_run=opts.dry_run,
    )


def _h_questions_list(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.questions import cmd_questions_list
    from cli.database.runtime import runtime_of

    opts = options(args, _QuestionsListOptions)
    return cmd_questions_list(
        gateway_access_from_boot(runtime_of(args).config),
        agent_id=opts.agent,
    )


def _h_questions_answer(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.questions import cmd_questions_answer
    from cli.database.runtime import runtime_of

    opts = options(args, _QuestionsAnswerOptions)
    runtime = runtime_of(args)
    try:
        answers = [_id_and_text(value) for value in opts.answer or []]
    except ValueError as exc:
        print(f"meiva: --answer {exc}", file=sys.stderr)
        return 2
    return cmd_questions_answer(
        gateway_access_from_boot(runtime.config),
        agent_id=opts.agent,
        answers=answers,
        skips=opts.skip or [],
        idempotency_key=runtime.new_id(),
    )


def _h_questions_skip(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.questions import cmd_questions_skip
    from cli.database.runtime import runtime_of

    opts = options(args, _QuestionsSkipOptions)
    runtime = runtime_of(args)
    return cmd_questions_skip(
        gateway_access_from_boot(runtime.config),
        agent_id=opts.agent,
        force=opts.force,
        stdin=runtime.terminal.stdin,
        rng=runtime.rng,
    )


def _id_and_text(value: str) -> tuple[int, str]:
    number, separator, text = value.partition("=")
    if not separator or not number.isdigit() or not text:
        raise ValueError("expects ID=TEXT")
    return int(number), text


def _add_timeline_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("timeline", help="read standing context and recent conversation")
    parser.add_argument("agent_id", type=_integer_or_uuid)
    parser.add_argument(
        "--limit", type=int, default=None, help="recent runtime events, 1..128 (default: 128)"
    )
    parser.add_argument("--before-seq", help="exclusive sequence cursor for older history")
    parser.add_argument("--after-id", type=int, help="Node mode: exclusive inbox cursor")
    parser.add_argument("--epoch", choices=("previous",), help="read the previous harness epoch")
    parser.set_defaults(func=_h_agents_timeline)


def _add_list_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agents_ls_p = sub.add_parser("ls", help="read one agent directory page")
    visibility = agents_ls_p.add_mutually_exclusive_group()
    visibility.add_argument(
        "--visible",
        dest="display_to_user",
        action="store_true",
        default=None,
        help="only agents visible to the user (default: both visible and hidden)",
    )
    visibility.add_argument(
        "--hidden", dest="display_to_user", action="store_false", help="only hidden agents"
    )
    agents_ls_p.add_argument("--query", default="", help="search agent IDs and labels")
    agents_ls_p.add_argument("--before-id", type=int, help="exclusive cursor from a prior page")
    agents_ls_p.add_argument("--limit", type=int, default=100, help="page size, 1..200")
    agents_ls_p.set_defaults(func=_h_agents_ls)


def _add_get_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("get", help="one agent's status, machine, harness and activity clocks")
    parser.add_argument("agent_id", type=int)
    parser.add_argument("--json", action="store_true", help="print the gateway response as JSON")
    parser.set_defaults(func=_h_agents_get)


def _add_inbox_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "inbox",
        help="one agent's inbound queue, newest first: pending, claimed and done messages",
    )
    parser.add_argument("agent_id", type=int)
    parser.add_argument("--status", choices=("pending", "claimed", "done"))
    parser.add_argument("--kind", help="message kind, e.g. chat, system_note, heartbeat")
    parser.add_argument("--source", help="exact source tag, e.g. user or agent:12")
    parser.add_argument(
        "--hours", type=float, help="the last N hours (default: the gateway's 24, at most 8760)"
    )
    parser.add_argument(
        "--limit", type=int, help="messages, 1..1000; default: the configured window"
    )
    parser.add_argument(
        "--full", action="store_true", help="print each message's whole text, not a preview"
    )
    parser.add_argument("--json", action="store_true", help="print the gateway response as JSON")
    parser.set_defaults(func=_h_agents_inbox)


def _add_send_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agents_send_p = sub.add_parser("send", help="deliver a chat message and wake an idle agent")
    agents_send_p.add_argument(
        "agent_id", type=_integer_or_uuid, help="target agent ID or UUID in Node mode"
    )
    agents_send_p.add_argument("content", help="message text")
    agents_send_p.add_argument(
        "--source",
        default=None,
        required=True,
        type=_validated_source,
        help="provenance of the message (required). 'user' sends as the human operator; "
        "'external_agent:NAME[:INSTANCE]' declares you as an external agent distinct from the user "
        "(e.g. external_agent:claude_code, external_agent:codex:run-1, external_agent:antigravity; "
        "self-asserted); 'shell:N' / 'watcher:N' mark a machine notice; 'schedule:N' a gateway schedule",
    )
    agents_send_p.add_argument(
        "--tail-file",
        default=None,
        help="append the tail of this file to the message (completion notices "
        "carry the end of the command's output this way)",
    )
    agents_send_p.add_argument(
        "--completion",
        action="store_true",
        help="mark this shell/watcher send as a platform completion (the agent's notice policy applies)",
    )
    operation = agents_send_p.add_mutually_exclusive_group()
    _ = operation.add_argument(
        "--client-message-id",
        default=None,
        type=_validated_operation_key,
        help="caller-owned key naming one message: repeating it with the same --source, "
        "target and text reports the original delivery instead of sending twice "
        "(another sender reusing it is another message)",
    )
    _ = operation.add_argument(
        "--new-operation",
        action="store_true",
        help="create a new Node message operation and print its retry key before submission",
    )
    agents_send_p.set_defaults(func=h_agents_send)


def _add_source_argument(*parsers: argparse.ArgumentParser) -> None:
    """One explicit-provenance `--source` flag for each lifecycle verb."""
    for lifecycle_parser in parsers:
        lifecycle_parser.add_argument(
            "--source",
            default=None,
            type=_validated_source,
            help="explicit provenance; 'user' = the human operator; never an authorization grant",
        )


# meiva:note
# Require an explicit `--message TEXT | --no-message` choice on each lifecycle verb.
def _add_message_choice(*parsers: argparse.ArgumentParser) -> None:
    for lifecycle_parser in parsers:
        group = lifecycle_parser.add_mutually_exclusive_group(required=True)
        group.add_argument(
            "--message",
            dest="message",
            type=_nonblank_message,
            default=None,
            metavar="TEXT",
            help="natural-language explanation delivered to the agent (who acted and why)",
        )
        group.add_argument(
            "--no-message",
            dest="message",
            action="store_const",
            const=None,
            help="explicitly omit an agent-facing explanation",
        )


def _h_agents_configure(args: argparse.Namespace) -> int:
    from cli.commands.agents.node_client import run_runtime_command

    return run_runtime_command(args)


def _h_agents_visibility(args: argparse.Namespace) -> int:
    from cli.commands.agents.visibility import cmd_visibility

    return cmd_visibility(args)


def _h_agents_release(args: argparse.Namespace) -> int:
    from cli.commands.agents.visibility import cmd_release

    return cmd_release(args)


def _add_visibility_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for name in ("hide", "unhide"):
        parser = sub.add_parser(name, help=f"{name} an agent in the user's sidebar")
        parser.add_argument("agent_id", type=int)
        parser.set_defaults(func=_h_agents_visibility)

    release = sub.add_parser("release", help="reclaim a live agent's runtime resources")
    release.add_argument("agent_id", type=int)
    release.add_argument("--hide", action="store_true", help="also hide the agent in the sidebar")
    release.add_argument("--message", type=_nonblank_message, help="note for the agent's next turn")
    _add_source_argument(release)
    release.set_defaults(func=_h_agents_release)


# meiva:note
# `meiva agents` — operator lifecycle ops (thin client over the gateway's
# creation + observed native control routes). Handlers defer runtime imports so
# `meiva --help` builds the parser without a configured .env. Verbs are ordered
# for reading, messaging, turn control, visibility and resource release.
def add_agents_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agents_p = sub.add_parser(
        "agents",
        help="observe + control agents: ls / timeline / send / interrupt / compact / restart / release / hide / unhide / transfer / get / inbox",
        allow_abbrev=False,
    )
    agents_p.add_argument(
        "--node-config",
        type=Path,
        help="explicit Node gateway connection JSON for ls, send and timeline",
    )
    agents_sub = agents_p.add_subparsers(dest="agents_cmd", required=True)

    _add_list_parser(agents_sub)
    _add_get_parser(agents_sub)

    _add_timeline_parser(agents_sub)

    _add_inbox_parser(agents_sub)

    _add_send_parser(agents_sub)
    configure = agents_sub.add_parser(
        "configure", help="change the local Agent Host runtime for subsequent turns"
    )
    configure.add_argument("agent_id", type=_integer_or_uuid)
    configure.add_argument(
        "--host-config",
        "--owner-config",
        dest="owner_config",
        type=Path,
        default=Path("~/.meiva-node/node.json"),
        help="local Agent Host node.json used to find its loopback port and credential",
    )
    act = configure.add_mutually_exclusive_group(required=True)
    act.add_argument("--model", help="explicit provider model")
    act.add_argument("--clear", action="store_true", help="restore the birth configuration")
    configure.add_argument("--harness", choices=["codex", "claude_code", "antigravity"])
    configure.add_argument("--reasoning-effort")
    configure.set_defaults(func=_h_agents_configure)

    int_p = agents_sub.add_parser(
        "interrupt", help="interrupt the agent's running turn and tell it why; it stays alive"
    )
    int_p.add_argument("agent_id", type=int, help="agent id to interrupt")
    int_p.add_argument(
        "-m",
        "--message",
        type=_nonblank_message,
        required=True,
        metavar="TEXT",
        help="the reason, delivered to the agent as your message right after a note that its "
        "turn was interrupted by you (required)",
    )
    int_p.set_defaults(func=_h_agents_interrupt)

    cmp_p = agents_sub.add_parser(
        "compact", help="queue a compaction of the agent's history for its next turn"
    )
    cmp_p.add_argument("agent_id", type=int, help="agent id to compact")
    cmp_p.set_defaults(func=_h_agents_compact)
    _add_visibility_parsers(agents_sub)

    rst_p = agents_sub.add_parser(
        "restart", help="restart the agent in place (history preserved unless the harness changes)"
    )
    rst_p.add_argument("agent_id", type=int, help="agent id to restart")
    rst_p.add_argument(
        "--config",
        default=None,
        type=_validated_config_json,
        help='config overlay as JSON (e.g. {"llm_model":"gpt-5.6-sol","reasoning_effort":"high"})',
    )
    rst_p.add_argument(
        "-m",
        "--message",
        type=_nonblank_message,
        required=True,
        metavar="TEXT",
        help=(
            "explanation delivered to the agent (required on restart); on a harness switch it is "
            "the only handoff, since the new harness cannot see the old conversation, so put "
            "the handoff here or point to a file"
        ),
    )
    restart_timing = rst_p.add_mutually_exclusive_group()
    restart_timing.add_argument("--at", help="one-shot future attempt: +60s, +10m or ISO timestamp")
    restart_timing.add_argument(
        "--at-turn-end",
        action="store_true",
        help="apply after the current turn ends (automatic for a self restart)",
    )
    rst_p.add_argument("--scheduled-attempt", action="store_true", help=argparse.SUPPRESS)
    rst_p.set_defaults(func=_h_agents_restart)

    tx_p = agents_sub.add_parser(
        "transfer", help="transfer a quiescent native agent and its workspace to another machine"
    )
    tx_p.add_argument("agent_id", type=int, help="agent id to transfer")
    tx_p.add_argument(
        "--to",
        dest="to_machine",
        required=True,
        type=_nonblank_machine,
        metavar="MACHINE",
        help="target machine name",
    )
    tx_p.add_argument("--at", help="one-shot future attempt: +60s, +10m or ISO timestamp")
    tx_p.add_argument(
        "--operation-key",
        type=_validated_operation_key,
        metavar="KEY",
        help="required request key chosen before submission; reuse it on retry",
    )
    tx_p.add_argument("--scheduled-attempt", action="store_true", help=argparse.SUPPRESS)
    tx_p.set_defaults(func=_h_agents_transfer)

    repair_history = agents_sub.add_parser(
        "repair-history", help="copy earlier record bindings from a previous runner"
    )
    repair_history.add_argument("agent_id", type=int)
    repair_history.add_argument("--from", dest="from_machine", required=True)
    repair_history.add_argument("--dry-run", action="store_true", help="list affected bindings")
    repair_history.set_defaults(func=_h_agents_repair_history)

    _add_source_argument(int_p, rst_p, tx_p)
    _add_message_choice(tx_p)
    _add_questions_parsers(sub)


def _add_questions_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    qp = sub.add_parser(
        "questions", help="list, answer and skip the questions agents ask (meiva.ui.ask)"
    )
    qsub = qp.add_subparsers(dest="questions_cmd", required=True)

    qlp = qsub.add_parser("list", help="list unresolved questions; filter with --agent")
    qlp.add_argument("--agent", type=int, default=None, help="agent id")
    qlp.set_defaults(func=_h_questions_list)

    qap = qsub.add_parser(
        "answer", help="settle every open question of one agent: answer or skip each"
    )
    qap.add_argument("--agent", type=int, required=True)
    qap.add_argument(
        "--answer",
        action="append",
        metavar="ID=TEXT",
        help="answer one question with a numbered reply (repeatable)",
    )
    qap.add_argument(
        "--skip", type=int, action="append", metavar="ID", help="skip one question (repeatable)"
    )
    qap.set_defaults(func=_h_questions_answer)

    qsp = qsub.add_parser("skip", help="skip every open question of one agent")
    qsp.add_argument("--agent", type=int, required=True)
    qsp.add_argument("--force", action="store_true")
    qsp.set_defaults(func=_h_questions_skip)
