from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import sys
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from base.api_contracts.conversation.chat.live_chat import SetChatVisibility
from base.api_contracts.conversation.timeline.timeline_v4 import TimelinePageV4
from base.api_contracts.host.agents.agent_roster import (
    AgentRosterEnvelope,
    RosterAgent,
    RosterPendingRuntime,
    read_roster_rows,
)
from base.api_contracts.host.transport.web.submissions import LabelSubmission, NestSubmission
from base.host.boundary.options import options
from base.host.net.auth import bearer_header
from base.paths import agent_workspace_path
from base.paths.home import user_home
from base.paths.host_home import host_home
from mmhr.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
    LabelResult,
    NestResult,
)
from mmhr.agent_host.invocation.host_runtime.host_json import host_json_document
from mmhr.agent_host.moving.contracts import MOVE_PATH, MoveLine
from mmhr.browser_http.contracts.fleet_activity import (
    FleetActivityQuery,
    FleetActivitySnapshot,
)
from mmhr.browser_http.contracts.receipts import (
    ChatViewReceipt,
    CompactQueuedReceipt,
    SendReceipt,
)
from mmhr.browser_http.contracts.session import BrowserError
from mmhr.host.host_bootstrap import (
    DEFAULT_HOST_PORT,
    LocalHostConnection,
    host_config_path,
    meiva_token_file,
)
from mmhr.host_deploy import LocalDeployConfig

from .node_questions import (
    AnswerOptions,
    QuestionsOptions,
    answer_questions,
    node_operation_key,
    print_questions,
)

_AGENTS = "/api/agents"
_FLEET_ACTIVITY = "/api/fleet/activity"
# How long a Node gateway call may take before the CLI reports a timeout (not unreachable).
GATEWAY_TIMEOUT_S = 10.0
# Longer than a configure waits for another machine to check the model against its catalogue.
_CONFIGURE_TIMEOUT_S = 30.0
_NODE_ERROR = TypeAdapter(dict[str, object])
# `/compact` queues a compaction instead of a message.
_SEND_RECEIPT: TypeAdapter[SendReceipt | CompactQueuedReceipt] = TypeAdapter(
    SendReceipt | CompactQueuedReceipt
)


@dataclass(frozen=True)
class _Connection:
    node_connection: LocalHostConnection
    agents_cmd: Literal[
        "ls",
        "path",
        "timeline",
        "send",
        "label",
        "hide",
        "unhide",
        "nest",
        "questions",
        "answer",
        "fleet-activity",
    ]


@dataclass(frozen=True)
class ListOptions:
    query: str
    limit: int | None


@dataclass(frozen=True)
class _PathOptions:
    agent_id: int | UUID


@dataclass(frozen=True)
class TimelineOptions:
    agent_id: int | UUID
    after: str | None
    limit: int | None


@dataclass(frozen=True)
class LabelOptions:
    agent_id: int | UUID
    text: str


@dataclass(frozen=True)
class VisibilityOptions:
    agent_ids: list[int | UUID]
    as_json: bool = False


@dataclass(frozen=True)
class FleetActivityOptions:
    since: str | None = None
    since_host: list[str] | None = None
    exclude_agent: list[str] | None = None
    no_messages: bool = False
    limit_per_host: int = 5000
    top_agents: int = 20
    failed_turns: int = 20
    as_json: bool = False


@dataclass(frozen=True)
class NestOptions:
    agent_id: int | UUID
    under: int | UUID | None


@dataclass(frozen=True)
class _SendOptions:
    agent_id: int | UUID
    source: str
    content: str
    queue: bool
    client_message_id: str | None
    node_operation_id: UUID | None


def _open_client(port: int, token_file: Path) -> httpx.Client:
    token = _read_token(token_file)
    return httpx.Client(
        base_url=f"http://127.0.0.1:{port}",
        headers=bearer_header(token),
        timeout=GATEWAY_TIMEOUT_S,
        trust_env=False,
        follow_redirects=False,
    )


def _read_token(path: Path) -> str:
    if not path.is_absolute():
        raise ValueError("host token_file must be an absolute path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError("host token_file must be a regular file with mode 0600")
        token = stream.read(258).strip()
        if stream.read(1) or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None:
            raise ValueError("host token_file must contain 32 to 256 URL-safe characters")
    return token


def _node_document(home: Path) -> dict[str, object]:
    """Read the bootstrap for the same Host whose token the connection uses."""
    config_path = host_config_path(home)
    if not config_path.exists():
        raise ValueError(f"host home {home} has no host.json, which names its Host's port")
    return host_json_document(config_path.read_bytes(), home=home)


def _node_deploy(document: Mapping[str, object], home: Path) -> LocalDeployConfig:
    deploy = document.get("deploy")
    if deploy is None:
        raise ValueError(
            f"{host_config_path(home)} has no `deploy` section, whose `browser_port` is its Host's port"
        )
    return LocalDeployConfig.model_validate_json(json.dumps(deploy))


def discover_node_connection(
    env: Mapping[str, str], *, user_home: Path
) -> LocalHostConnection | None:
    home = host_home(env, user_home=user_home)
    token_file = meiva_token_file(home)
    if _usable_token(token_file) is None:
        return None
    deploy = _node_deploy(_node_document(home), home)
    return LocalHostConnection(token_file=token_file, browser_port=deploy.browser_port)


def _usable_token(path: Path) -> Path | None:
    try:
        _ = _read_token(path)
    except OSError:
        return None
    return path


def _after_turn(waiting: RosterPendingRuntime | None) -> str:
    """The settings an Agent takes when its turn ends, and why it could not take them yet."""
    if waiting is None:
        return "-"
    settings = (waiting.harness.value, waiting.model, waiting.reasoning_effort)
    text = " ".join(word for word in settings if word is not None)
    return text if waiting.problem is None else f"{text} ({' '.join(waiting.problem.split())})"


def _read_roster(client: httpx.Client) -> AgentRosterEnvelope[object]:
    response = client.get(_AGENTS).raise_for_status()
    return AgentRosterEnvelope[object].model_validate_json(response.content)


def print_agents(client: httpx.Client, opts: ListOptions) -> None:
    if opts.limit is not None and opts.limit < 1:
        raise ValueError("Node agent list --limit must be at least 1")
    roster = _read_roster(client)
    print("alias\tuuid\tnode\tharness\tvisible\tlabel\tlast_active_at\tafter_turn")
    rows = [
        (
            "-" if row.alias is None else str(row.alias),
            str(row.agent),
            row.node,
            row.harness,
            "yes" if row.display_to_user else "no",
            row.label or "-",
            "-" if row.last_active_at is None else row.last_active_at.isoformat(),
            _after_turn(row.pending_runtime),
        )
        for _, row in read_roster_rows(roster.agents, lambda issue: print(issue, file=sys.stderr))
    ]
    query = opts.query.casefold()
    selected = [row for row in rows if query in "\t".join(row[:-2]).casefold()]
    shown = selected if opts.limit is None else selected[: opts.limit]
    for row in shown:
        print(*row, sep="\t")
    for node in roster.unavailable_hosts:
        print(f"incomplete: {node}", file=sys.stderr)
    if len(shown) < len(selected):
        print(
            f"{len(selected) - len(shown)} more agent(s); raise --limit or narrow --query",
            file=sys.stderr,
        )


def print_timeline(client: httpx.Client, opts: TimelineOptions) -> None:
    params = {"after_seq": opts.after, "limit": opts.limit}
    agent = opts.agent_id
    response = client.get(
        f"{_AGENTS}/{agent}/timeline",
        params={key: val for key, val in params.items() if val is not None},
    ).raise_for_status()
    _ = TimelinePageV4.model_validate_json(response.content)
    print(response.text)


def set_label(client: httpx.Client, opts: LabelOptions) -> None:
    response = client.post(
        f"{_AGENTS}/{opts.agent_id}/label",
        json=LabelSubmission(label=opts.text).model_dump(mode="json"),
    )
    if response.status_code in {400, 403, 404, 409, 422}:
        error = BrowserError.model_validate_json(response.content)
        raise ValueError(f"label refused: {error.error or error.code}")
    reply = LabelResult.model_validate_json(response.raise_for_status().content)
    print(f"{reply.agent}\t{reply.label or '-'}")


def _visibility_error(response: httpx.Response) -> str:
    if response.status_code in {400, 403, 404, 409, 422}:
        with suppress(ValidationError):
            error = BrowserError.model_validate_json(response.content)
            return error.error or error.code or _node_http_error(response)
    return _node_http_error(response)


def set_visibility(client: httpx.Client, opts: VisibilityOptions, *, hidden: bool) -> int:
    verb = "hide" if hidden else "unhide"
    payload = SetChatVisibility(action="set_chat_visibility", hidden=hidden).model_dump(mode="json")
    results: list[dict[str, object]] = []
    failed = False
    for target in opts.agent_ids:
        try:
            response = client.post(f"{_AGENTS}/{target}/view", json=payload)
            if response.status_code in {400, 403, 404, 409, 422}:
                print(
                    f"meiva agents {verb}: {target}: {_visibility_error(response)}",
                    file=sys.stderr,
                )
                failed = True
                continue
            receipt = ChatViewReceipt.model_validate_json(response.raise_for_status().content)
        except ValidationError as exc:
            print(f"meiva agents {verb}: {target}: invalid host response: {exc}", file=sys.stderr)
            failed = True
            continue
        except httpx.HTTPStatusError as exc:
            print(
                f"meiva agents {verb}: {target}: {_visibility_error(exc.response)}",
                file=sys.stderr,
            )
            failed = True
            continue
        except httpx.TimeoutException:
            print(
                f"meiva agents {verb}: {target}: host did not answer in time "
                f"({GATEWAY_TIMEOUT_S:g} s)",
                file=sys.stderr,
            )
            failed = True
            continue
        except httpx.RequestError:
            print(f"meiva agents {verb}: {target}: host is unreachable", file=sys.stderr)
            failed = True
            continue
        if opts.as_json:
            results.append(receipt.model_dump(mode="json"))
        else:
            state = "hidden" if receipt.chat_view.hidden else "visible"
            print(f"{receipt.agent}\t{state}")
    if opts.as_json:
        print(json.dumps(results))
    return 1 if failed else 0


def _roster_match(roster: AgentRosterEnvelope[object], target: int | UUID) -> RosterAgent | None:
    for _, row in read_roster_rows(roster.agents, lambda issue: print(issue, file=sys.stderr)):
        if (row.alias if isinstance(target, int) else row.agent) == target:
            return row
    return None


def _roster_uuid(client: httpx.Client, target: int | UUID) -> UUID:
    """The UUID of an Agent named by alias or UUID; an alias is looked up in the roster."""
    if isinstance(target, UUID):
        return target
    row = _roster_match(_read_roster(client), target)
    if row is None:
        raise ValueError(f"no agent has alias {target}")
    return row.agent


def _print_agent_path(client: httpx.Client, host: LocalHostConnection, opts: _PathOptions) -> None:
    roster = _read_roster(client)
    row = _roster_match(roster, opts.agent_id)
    if row is None:
        for node in roster.unavailable_hosts:
            print(f"incomplete: {node}", file=sys.stderr)
        raise ValueError(f"no agent matches {opts.agent_id}")
    home = host.token_file.parent
    document = _node_document(home)
    local_node = document.get("node")
    if not isinstance(local_node, str) or not local_node:
        raise ValueError(f"{host_config_path(home)} does not name its node")
    agent = str(row.agent) if row.alias is None else f"#{row.alias} ({row.agent})"
    if row.has_workspace is False:
        raise ValueError(f"Agent {agent} has no local workspace (registered on host {row.node}).")
    if row.node != local_node:
        raise ValueError(f"Agent {agent} is on host {row.node}, not this host ({local_node}).")
    if row.has_workspace is None:
        raise ValueError(f"Host {local_node} did not report whether Agent {agent} has a workspace.")
    meiva_home = _node_deploy(document, home).meiva_home_for(user_home=user_home()).resolve()
    print(agent_workspace_path(meiva_home, row.agent))


def set_nest(client: httpx.Client, opts: NestOptions) -> None:
    agent = _roster_uuid(client, opts.agent_id)
    under = None if opts.under is None else _roster_uuid(client, opts.under)
    response = client.post(
        f"{_AGENTS}/{agent}/nest",
        json=NestSubmission(nested_under=under).model_dump(mode="json"),
    )
    if response.status_code in {400, 403, 404, 409, 422}:
        error = BrowserError.model_validate_json(response.content)
        raise ValueError(f"nest refused: {error.error or error.code}")
    reply = NestResult.model_validate_json(response.raise_for_status().content)
    print(f"{reply.agent}\t{reply.nested_under or '-'}")


def _parse_since_hosts(items: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items or ():
        host, sep, value = item.partition("=")
        if not sep or not host or not value:
            raise ValueError(f"invalid --since-host entry {item!r}: expected HOST=ISO")
        parsed[host] = value
    return parsed


def print_fleet_activity(client: httpx.Client, opts: FleetActivityOptions) -> None:
    payload: dict[str, object] = {
        "since": opts.since,
        "since_by_host": _parse_since_hosts(opts.since_host),
        "exclude_agents": list(opts.exclude_agent or ()),
        "include_messages": not opts.no_messages,
        "limit_per_host": opts.limit_per_host,
        "top_agents_limit": opts.top_agents,
        "failed_turns_limit": opts.failed_turns,
    }
    query = FleetActivityQuery.model_validate(payload)
    response = client.post(_FLEET_ACTIVITY, json=query.model_dump(mode="json")).raise_for_status()
    snapshot = FleetActivitySnapshot.model_validate_json(response.content)
    if opts.as_json:
        print(snapshot.model_dump_json())
        return
    totals = snapshot.totals
    print(
        f"totals\tmessages={totals.user_messages}\tspawns={totals.spawned_agents}\t"
        f"turns={totals.turns}\tfailed={totals.failed_turns}\t"
        f"work_s={totals.active_work_seconds}\tcalls={totals.model_calls}\t"
        f"in={totals.tokens_in}\tout={totals.tokens_out}\treasoning={totals.tokens_reasoning}\t"
        f"cache_read={totals.cache_read}\tcost_usd={totals.cost_usd}"
    )
    for host, metrics in snapshot.metrics_by_host.items():
        wm = snapshot.host_watermarks[host].isoformat()
        trunc = "\ttruncated=yes" if metrics.messages_truncated else ""
        print(
            f"host\t{host}\twatermark={wm}\tmessages={metrics.user_messages}\t"
            f"spawns={metrics.spawned_agents}\tturns={metrics.turns}\t"
            f"failed={metrics.failed_turns}\tcost_usd={metrics.cost_usd}{trunc}"
        )
    if snapshot.messages:
        print("received_at\thost\talias\tagent\tlabel\tkind\tinbox_id\ttext")
        for item in snapshot.messages:
            single_line = " ".join(item.text.splitlines()).replace("\t", " ")
            print(
                item.received_at.isoformat(),
                item.host,
                "-" if item.alias is None else str(item.alias),
                str(item.agent),
                item.label or "-",
                item.kind,
                str(item.inbox_id),
                single_line,
                sep="\t",
            )
    for host in snapshot.unavailable_hosts:
        print(f"incomplete: {host}", file=sys.stderr)


def _send(client: httpx.Client, opts: _SendOptions) -> None:
    if opts.source != "user":
        raise ValueError("Node sends support --source user for user chat")
    key = opts.client_message_id
    if opts.node_operation_id is not None:
        key = node_operation_key(opts.node_operation_id)
    if key is None:
        raise ValueError(
            "supply --new-operation for a new Node chat or --client-message-id to retry"
        )
    agent = opts.agent_id
    delivery = "queue" if opts.queue else "steer"
    try:
        response = client.post(
            f"{_AGENTS}/{agent}/inbox",
            json={"operation_key": key, "content": opts.content, "delivery": delivery},
        )
        _ = response.raise_for_status()
    except (httpx.HTTPError, KeyboardInterrupt) as error:
        refused = isinstance(error, httpx.HTTPStatusError) and error.response.is_client_error
        if opts.client_message_id is None and not refused:
            print(
                f"meiva agents: the message may or may not have arrived; to try again without a "
                f"second one, use --client-message-id {key}",
                file=sys.stderr,
            )
        raise
    receipt = _SEND_RECEIPT.validate_json(response.content)
    if receipt.operation_key != key:
        raise ValueError("host returned a receipt for another operation")
    print(response.text)


def runtime_arguments(argv: list[str], env: Mapping[str, str], *, user_home: Path) -> list[str]:
    if "--host-config" in {arg.partition("=")[0] for arg in argv[2:]}:
        return argv
    path = host_config_path(host_home(env, user_home=user_home))
    return [*argv, "--host-config", str(path)]


class _HostConfig(BaseModel):
    port: int = Field(default=DEFAULT_HOST_PORT, gt=0, le=65535)


@dataclass(frozen=True)
class _RuntimeOptions:
    agent_id: int | UUID
    host_config: Path
    model: str | None
    harness: str | None
    reasoning_effort: str | None
    clear: bool
    message: str | None = None


class _Configured(BaseModel):
    # A peer on an older release says nothing of it.
    pending_runtime: RosterPendingRuntime | None = None


def _configure(host_config: Path, payload: dict[str, object]) -> int:
    try:
        config_path = host_config.expanduser()
        host = _HostConfig.model_validate_json(config_path.read_bytes())
        token_file = meiva_token_file(config_path.parent)
        with _open_client(host.port, token_file) as client:
            response = client.post(
                RUNTIME_CONFIGURE_PATH, json=payload, timeout=_CONFIGURE_TIMEOUT_S
            )
        if response.is_error:
            error = _NODE_ERROR.validate_json(response.content).get("error")
            print(
                f"meiva agents configure: Agent Host HTTP {response.status_code} ({error})",
                file=sys.stderr,
            )
            return 1
        print(response.text)
        if _Configured.model_validate_json(response.content).pending_runtime is not None:
            print("Saved. It takes effect when the running turn ends.", file=sys.stderr)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"meiva agents configure: {exc}", file=sys.stderr)
        return 1
    return 0


@dataclass(frozen=True)
class _TransferOptions:
    agent_id: int | UUID
    host_config: Path
    to: str | None
    message: str | None
    cancel: bool


def run_transfer_command(args: argparse.Namespace) -> int:
    opts = options(args, _TransferOptions)
    if opts.cancel and opts.message is not None:
        print("meiva agents transfer: --cancel takes no --message", file=sys.stderr)
        return 1
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    payload: dict[str, object] = {
        "agent": agent,
        "to": opts.to,
        "message": opts.message,
        "cancel": opts.cancel,
    }
    try:
        config_path = opts.host_config.expanduser()
        host = _HostConfig.model_validate_json(config_path.read_bytes())
        with _open_client(host.port, meiva_token_file(config_path.parent)) as client:
            return _follow_move(client, payload)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"meiva agents transfer: {exc}", file=sys.stderr)
        return 1


def _follow_move(client: httpx.Client, payload: dict[str, object]) -> int:
    """Print the move's progress. Leaving early does not stop it."""
    # The Host writes at least a blank line every few seconds while it works.
    timeout = httpx.Timeout(_CONFIGURE_TIMEOUT_S)
    with client.stream("POST", MOVE_PATH, json=payload, timeout=timeout) as response:
        if response.is_error:
            print(f"meiva agents transfer: Agent Host HTTP {response.status_code}", file=sys.stderr)
            return 1
        for text in response.iter_lines():
            if not text:
                continue
            said = MoveLine.model_validate_json(text)
            if said.error is not None:
                print(f"meiva agents transfer: {said.error}", file=sys.stderr)
                if said.unfinished is not None:
                    again = f"meiva agents transfer {payload['agent']} --to {shlex.quote(said.unfinished)}"
                    print(f"Finish it with: {again}", file=sys.stderr)
                return 1
            if said.done:
                return 0
            print(said.line, flush=True)
    print("meiva agents transfer: the reply ended early; see `meiva agents ls`", file=sys.stderr)
    return 1


def run_runtime_command(args: argparse.Namespace) -> int:
    opts = options(args, _RuntimeOptions)
    if opts.clear and (opts.harness is not None or opts.reasoning_effort is not None):
        print(
            "meiva agents configure: --clear cannot be combined with runtime settings",
            file=sys.stderr,
        )
        return 1
    if not opts.clear and (opts.model is None or not opts.model.strip()):
        print("meiva agents configure: supply an explicit --model or use --clear", file=sys.stderr)
        return 1
    pin: dict[str, object] | None = (
        None
        if opts.clear
        else {
            "model": opts.model,
            "harness": opts.harness,
            "reasoning_effort": opts.reasoning_effort,
        }
    )
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    payload: dict[str, object] = {"agent": agent, "override": pin}
    if opts.message is not None:
        payload["message"] = opts.message
    return _configure(opts.host_config, payload)


# meiva:note
# An authenticated client of this machine's Node gateway, for the other Node verb groups
# (`meiva schedules`). Token errors raise `ValueError` or `OSError`; the caller owns the error text.
def open_node_gateway(connection: LocalHostConnection) -> httpx.Client:
    return _open_client(connection.browser_port, connection.token_file)


def _node_http_error(response: httpx.Response) -> str:
    status = f"host returned HTTP {response.status_code}"
    try:
        reason = BrowserError.model_validate_json(response.content).error
    except ValueError:
        return status
    return status if reason is None else f"{status}: {reason}"


def _dispatch_node_command(
    client: httpx.Client, connection: _Connection, args: argparse.Namespace
) -> int:
    match connection.agents_cmd:
        case "ls":
            print_agents(client, options(args, ListOptions))
        case "path":
            _print_agent_path(client, connection.node_connection, options(args, _PathOptions))
        case "timeline":
            print_timeline(client, options(args, TimelineOptions))
        case "send":
            _send(client, options(args, _SendOptions))
        case "label":
            set_label(client, options(args, LabelOptions))
        case "hide":
            return set_visibility(client, options(args, VisibilityOptions), hidden=True)
        case "unhide":
            return set_visibility(client, options(args, VisibilityOptions), hidden=False)
        case "nest":
            set_nest(client, options(args, NestOptions))
        case "questions":
            print_questions(client, options(args, QuestionsOptions))
        case "answer":
            return answer_questions(client, options(args, AnswerOptions))
        case "fleet-activity":
            print_fleet_activity(client, options(args, FleetActivityOptions))
    return 0


def run_node_command(args: argparse.Namespace) -> int:
    connection = options(args, _Connection)
    try:
        with open_node_gateway(connection.node_connection) as client:
            return _dispatch_node_command(client, connection, args)
    except ValidationError as exc:
        print(
            f"meiva agents: invalid host configuration or response: {exc}",
            file=sys.stderr,
        )
        return 1
    except httpx.HTTPStatusError as exc:
        print(f"meiva agents: {_node_http_error(exc.response)}", file=sys.stderr)
        return 1
    except httpx.TimeoutException:
        print(
            f"meiva agents: host did not answer in time ({GATEWAY_TIMEOUT_S:g} s)",
            file=sys.stderr,
        )
        return 1
    except httpx.RequestError:
        print("meiva agents: host is unreachable", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"meiva agents: {exc}", file=sys.stderr)
        return 1
