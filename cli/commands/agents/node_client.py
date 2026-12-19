from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.agents.history.live_timeline import LiveTimelinePage
from base.api_contracts.agent_roster import AgentRosterEnvelope, read_roster_rows
from base.host.boundary.options import options
from base.host.host_bootstrap import (
    DEFAULT_HOST_PORT,
    LocalHostConnection,
    default_local_token_file,
    host_config_path,
)
from base.host.net.auth import bearer_header
from base.paths.host_home import host_home
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.contracts import (
    RUNTIME_CONFIGURE_PATH,
    LabelBody,
    LabelResult,
    SendReceipt,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_json import host_json_document
from services.agent_runner.host_deploy import DEFAULT_BROWSER_PORT, LocalDeployConfig

from .node_questions import (
    AnswerOptions,
    QuestionsOptions,
    answer_questions,
    node_operation_key,
    print_questions,
)

_AGENTS = "/api/agents"
# How long a Node gateway call may take before the CLI reports a timeout (not unreachable).
GATEWAY_TIMEOUT_S = 10.0
_NODE_ERROR = TypeAdapter(dict[str, object])
_FALLBACK_JSON = TypeAdapter(list[dict[str, object]])


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    url: str
    token_file: Path


@dataclass(frozen=True)
class _Connection:
    node_config: Path | None
    node_connection: LocalHostConnection | None
    agents_cmd: Literal["ls", "timeline", "send", "label", "questions", "answer"]


@dataclass(frozen=True)
class ListOptions:
    query: str
    limit: int | None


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
class _SendOptions:
    agent_id: int | UUID
    source: str
    content: str
    queue: bool
    client_message_id: str | None
    node_operation_id: UUID | None


def _open_client(config: _Config) -> httpx.Client:
    url = urlsplit(config.url)
    if url.scheme not in {"https", "http"} or not url.hostname:
        raise ValueError("the Node gateway URL must be an HTTPS or loopback HTTP origin")
    if url.username is not None or url.path not in {"", "/"} or url.query or url.fragment:
        raise ValueError("the Node gateway URL must be an origin without credentials")
    if url.port == 0:
        raise ValueError("the Node gateway port must be positive")
    if url.scheme == "http":
        try:
            loopback = ipaddress.ip_address(url.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("a non-loopback Node gateway URL requires HTTPS")
    token = _read_token(config.token_file)
    return httpx.Client(
        base_url=url.geturl(),
        headers=bearer_header(token),
        timeout=GATEWAY_TIMEOUT_S,
        trust_env=False,
        follow_redirects=False,
    )


def _read_token(path: Path) -> str:
    if not path.is_absolute():
        raise ValueError("Node gateway token_file must be an absolute path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError("Node gateway token_file must be a regular file with mode 0600")
        token = stream.read(258).strip()
        if stream.read(1) or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None:
            raise ValueError("Node gateway token_file must contain 32 to 256 URL-safe characters")
    return token


def _host_discovery(home: Path) -> tuple[Path, int]:
    config_path = host_config_path(home)
    if not config_path.exists():
        return default_local_token_file(home), DEFAULT_BROWSER_PORT
    document = host_json_document(config_path.read_bytes(), home=home)
    token = document.get("local_token_file")
    if not isinstance(token, str) or not token:
        raise ValueError(f"{config_path} local_token_file must be a path string")
    deploy = document.get("deploy")
    browser_port = (
        DEFAULT_BROWSER_PORT
        if deploy is None
        else LocalDeployConfig.model_validate_json(json.dumps(deploy)).browser_port
    )
    return Path(token), browser_port


def discover_node_connection(
    argv: list[str], env: Mapping[str, str], *, user_home: Path
) -> tuple[list[str], LocalHostConnection | None] | None:
    if configured := env.get("MEIVA_NODE_CLIENT_CONFIG"):
        path = user_home / configured[2:] if configured.startswith("~/") else Path(configured)
        return [argv[0], "--node-config", str(path), *argv[1:]], None
    home = host_home(env, user_home=user_home)
    token_file, browser_port = _host_discovery(home)
    if _usable_token(token_file) is None:
        return None
    return argv, LocalHostConnection(token_file=token_file, browser_port=browser_port)


def discover_node_token(env: Mapping[str, str], *, user_home: Path) -> Path | None:
    token_file, _ = _host_discovery(host_home(env, user_home=user_home))
    return _usable_token(token_file)


def _usable_token(path: Path) -> Path | None:
    try:
        _ = _read_token(path)
    except OSError:
        return None
    return path


def print_agents(client: httpx.Client, opts: ListOptions) -> None:
    if opts.limit is not None and opts.limit < 1:
        raise ValueError("Node agent list --limit must be at least 1")
    response = client.get(_AGENTS).raise_for_status()
    print("alias\tuuid\tnode\tharness\tvisible\tlabel")
    roster = AgentRosterEnvelope[object].model_validate_json(response.content)
    rows = [
        (
            "-" if row.alias is None else str(row.alias),
            str(row.agent),
            row.node,
            row.harness,
            "yes" if row.display_to_user else "no",
            row.label or "-",
        )
        for _, row in read_roster_rows(roster.agents, lambda issue: print(issue, file=sys.stderr))
    ]
    query = opts.query.casefold()
    selected = [row for row in rows if query in "\t".join(map(str, row)).casefold()]
    shown = selected if opts.limit is None else selected[: opts.limit]
    for row in shown:
        print(*row, sep="\t")
    for node in roster.incomplete_nodes:
        print(f"incomplete: {node}", file=sys.stderr)
    if len(shown) < len(selected):
        print(
            f"{len(selected) - len(shown)} more agent(s); raise --limit or narrow --query",
            file=sys.stderr,
        )


def print_timeline(client: httpx.Client, opts: TimelineOptions) -> None:
    params = {"after": opts.after, "limit": opts.limit}
    agent = opts.agent_id
    response = client.get(
        f"{_AGENTS}/{agent}/timeline",
        params={key: val for key, val in params.items() if val is not None},
    ).raise_for_status()
    _ = LiveTimelinePage.model_validate_json(response.content)
    print(response.text)


def set_label(client: httpx.Client, opts: LabelOptions) -> None:
    response = client.post(
        f"{_AGENTS}/{opts.agent_id}/label",
        json=LabelBody(label=opts.text).model_dump(mode="json"),
    )
    if response.status_code in {400, 404, 409, 422}:
        error = _NODE_ERROR.validate_json(response.content)
        raise ValueError(f"label refused: {error.get('error') or error.get('detail')}")
    reply = LabelResult.model_validate_json(response.raise_for_status().content)
    print(f"{reply.agent}\t{reply.label or '-'}")


def _send(client: httpx.Client, opts: _SendOptions) -> None:
    if opts.source != "user":
        raise ValueError("Node sends support --source user for operator chat")
    key = opts.client_message_id
    if opts.node_operation_id is not None:
        key = node_operation_key(opts.node_operation_id)
        print(f"meiva agents: retry with --client-message-id {key}", file=sys.stderr, flush=True)
    if key is None:
        raise ValueError(
            "supply --new-operation for a new Node chat or --client-message-id to retry"
        )
    agent = opts.agent_id
    delivery = "queue" if opts.queue else "steer"
    response = client.post(
        f"{_AGENTS}/{agent}/inbox",
        json={"operation_key": key, "content": opts.content, "delivery": delivery},
    )
    _ = response.raise_for_status()
    receipt = SendReceipt.model_validate_json(response.content)
    if receipt.operation_key != key:
        raise ValueError("Node gateway returned a receipt for another operation")
    print(response.text)


def runtime_arguments(argv: list[str], env: Mapping[str, str], *, user_home: Path) -> list[str]:
    if "--host-config" in {arg.partition("=")[0] for arg in argv[2:]}:
        return argv
    path = host_config_path(host_home(env, user_home=user_home))
    return [*argv, "--host-config", str(path)]


class _HostConfig(BaseModel):
    port: int = Field(default=DEFAULT_HOST_PORT, gt=0, le=65535)
    local_token_file: Path | None = None


@dataclass(frozen=True)
class _RuntimeOptions:
    agent_id: int | UUID
    host_config: Path
    model: str | None
    harness: str | None
    reasoning_effort: str | None
    clear: bool
    quota_fallback: str | None = None
    message: str | None = None


def _post_host_local(
    *,
    command: str,
    host_config: Path,
    path: str,
    payload: dict[str, object],
) -> int:
    try:
        config_path = host_config.expanduser()
        host = _HostConfig.model_validate_json(config_path.read_bytes())
        token_file = host.local_token_file or default_local_token_file(config_path.parent)
        config = _Config(url=f"http://127.0.0.1:{host.port}", token_file=token_file)
        with _open_client(config) as client:
            response = client.post(path, json=payload)
        if response.is_error:
            error = _NODE_ERROR.validate_json(response.content).get("error")
            print(
                f"meiva agents {command}: Agent Host HTTP {response.status_code} ({error})",
                file=sys.stderr,
            )
            return 1
        print(response.text)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"meiva agents {command}: {exc}", file=sys.stderr)
        return 1
    return 0


def run_runtime_command(args: argparse.Namespace) -> int:
    opts = options(args, _RuntimeOptions)
    if opts.clear and any(
        value is not None for value in (opts.harness, opts.reasoning_effort, opts.quota_fallback)
    ):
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
    if pin is not None and opts.quota_fallback is not None:
        try:
            pin["quota_fallback"] = _FALLBACK_JSON.validate_json(opts.quota_fallback)
        except ValidationError:
            print(
                "meiva agents configure: --quota-fallback requires a JSON array of objects",
                file=sys.stderr,
            )
            return 1
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    payload: dict[str, object] = {"agent": agent, "override": pin}
    if opts.message is not None:
        payload["message"] = opts.message
    return _post_host_local(
        command="configure",
        host_config=opts.host_config,
        path=RUNTIME_CONFIGURE_PATH,
        payload=payload,
    )


@dataclass(frozen=True)
class _ReconcileOptions:
    agent_id: int | UUID
    host_config: Path
    inbox_id: int
    session_id: str | None
    provider_turn_id: str | None
    dry_run: bool


def run_reconcile_command(args: argparse.Namespace) -> int:
    opts = options(args, _ReconcileOptions)
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    payload: dict[str, object] = {
        "agent": agent,
        "inbox_id": opts.inbox_id,
        "dry_run": opts.dry_run,
    }
    if opts.session_id is not None:
        payload["session_id"] = opts.session_id
    if opts.provider_turn_id is not None:
        payload["provider_turn_id"] = opts.provider_turn_id
    return _post_host_local(
        command="reconcile",
        host_config=opts.host_config,
        path="/host-local/reconcile",
        payload=payload,
    )


@dataclass(frozen=True)
class _SettleOptions:
    agent_id: int | UUID
    host_config: Path
    inbox_id: int
    dry_run: bool


def run_settle_command(args: argparse.Namespace) -> int:
    opts = options(args, _SettleOptions)
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    return _post_host_local(
        command="settle",
        host_config=opts.host_config,
        path="/host-local/settle",
        payload={
            "agent": agent,
            "inbox_id": opts.inbox_id,
            "dry_run": opts.dry_run,
        },
    )


def _load_config(path: Path) -> _Config:
    return _Config.model_validate_json(path.read_bytes())


def _connection_config(
    node_config: Path | None, node_connection: LocalHostConnection | None
) -> _Config:
    if node_config is not None:
        return _load_config(node_config)
    if node_connection is not None:
        return _Config(
            url=f"http://127.0.0.1:{node_connection.browser_port}",
            token_file=node_connection.token_file,
        )
    raise ValueError("Node gateway connection is required")


# meiva:note
# An authenticated client of the Node gateway named by `--node-config` or a discovered local token,
# for the other Node verb groups (`meiva schedules`). Configuration errors raise `ValueError` or
# `ValidationError`; the caller owns the error text.
def open_node_gateway(
    node_config: Path | None, node_connection: LocalHostConnection | None
) -> httpx.Client:
    return _open_client(_connection_config(node_config, node_connection))


def _node_http_error(response: httpx.Response) -> str:
    if response.status_code == 409:
        with suppress(ValidationError):
            error = _NODE_ERROR.validate_json(response.content)
            if error.get("code") == "ambiguous_alias" and isinstance(
                message := error.get("error"), str
            ):
                return message
    return f"Node gateway returned HTTP {response.status_code}"


def run_node_command(args: argparse.Namespace) -> int:
    connection = options(args, _Connection)
    try:
        config = _connection_config(connection.node_config, connection.node_connection)
        with _open_client(config) as client:
            match connection.agents_cmd:
                case "ls":
                    print_agents(client, options(args, ListOptions))
                case "timeline":
                    print_timeline(client, options(args, TimelineOptions))
                case "send":
                    _send(client, options(args, _SendOptions))
                case "label":
                    set_label(client, options(args, LabelOptions))
                case "questions":
                    print_questions(client, options(args, QuestionsOptions))
                case "answer":
                    return answer_questions(client, options(args, AnswerOptions))
    except ValidationError as exc:
        print(
            f"meiva agents: invalid Node connection configuration or gateway response: {exc}",
            file=sys.stderr,
        )
        return 1
    except httpx.HTTPStatusError as exc:
        print(f"meiva agents: {_node_http_error(exc.response)}", file=sys.stderr)
        return 1
    except httpx.TimeoutException:
        print(
            f"meiva agents: Node gateway did not answer in time ({GATEWAY_TIMEOUT_S:g} s)",
            file=sys.stderr,
        )
        return 1
    except httpx.RequestError:
        print("meiva agents: Node gateway is unreachable", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"meiva agents: {exc}", file=sys.stderr)
        return 1
    return 0
