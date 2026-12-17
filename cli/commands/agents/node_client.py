from __future__ import annotations

import argparse
import ipaddress
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.api_contracts.runtime_event import LegacyAgentAlias
from base.host.boundary.options import options
from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from base.host.net.auth import bearer_header
from base.paths.home import home_from_env

from .node_questions import AnswerOptions, QuestionsOptions, answer_questions, print_questions

_AGENTS = "/api/agents"
_NODE_ERROR = TypeAdapter(dict[str, object])


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    url: str
    token_file: Path
    aliases: dict[str, UUID7] = Field(default_factory=dict)

    def agent(self, client: httpx.Client, supplied: int | UUID) -> UUID:
        if isinstance(supplied, UUID):
            return supplied
        response = client.get(f"{_AGENTS}/aliases/{supplied}")
        if response.status_code == 404:
            raise ValueError(f"agent alias {supplied} is absent from the verified Node directory")
        agent = _RESOLVED_ALIAS.validate_json(response.raise_for_status().content, strict=True)[
            "agent"
        ]
        expected = self.aliases.get(str(supplied))
        if expected is not None and agent != expected:
            raise ValueError(f"agent alias {supplied} conflicts with the Node client configuration")
        return agent


class _Agent(TypedDict):
    agent: str
    generation: int
    harness: str
    node: str
    alias: NotRequired[LegacyAgentAlias]


class _ResolvedAlias(TypedDict):
    agent: UUID7


class _Roster(TypedDict):
    agents: list[_Agent]


class _Timeline(TypedDict):
    entries: list[dict[str, object]]
    next_after_id: int | None


class _Receipt(TypedDict):
    agent: str
    generation: int
    operation_key: str
    digest: str
    inbox_id: int
    inbox_operation_id: str
    inserted: bool


_ROSTER = TypeAdapter(_Roster)
_RESOLVED_ALIAS = TypeAdapter(_ResolvedAlias)
_TIMELINE = TypeAdapter(_Timeline)
_RECEIPT = TypeAdapter(_Receipt)


@dataclass(frozen=True)
class _Connection:
    node_config: Path | None
    node_token_file: Path | None
    agents_cmd: Literal["ls", "timeline", "send", "questions", "answer"]


@dataclass(frozen=True)
class _ListOptions:
    query: str
    limit: int


@dataclass(frozen=True)
class _TimelineOptions:
    agent_id: int | UUID
    after_id: int | None
    limit: int | None


@dataclass(frozen=True)
class _SendOptions:
    agent_id: int | UUID
    source: str
    content: str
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
        timeout=10,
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


def discover_node_connection(
    argv: list[str], env: Mapping[str, str], *, user_home: Path
) -> tuple[list[str], Path | None] | None:
    if configured := env.get("MEIVA_NODE_CLIENT_CONFIG"):
        path = user_home / configured[2:] if configured.startswith("~/") else Path(configured)
        return [argv[0], "--node-config", str(path), *argv[1:]], None
    token = discover_node_token(env, user_home=user_home)
    return (argv, token) if token is not None else None


def discover_node_token(
    env: Mapping[str, str], *, user_home: Path, shared: Path = Path("/Users/Shared")
) -> Path | None:
    configured = env.get("MEIVA_NODE_HOME")
    if configured:
        home = user_home / configured[2:] if configured.startswith("~/") else Path(configured)
        return _usable_token(home / "node-gateway.token")
    for candidate in (
        home_from_env(env, user_home=user_home) / "host/node-gateway.token",
        user_home / ".meiva-node/node-gateway.token",
    ):
        if (standard := _usable_token(candidate)) is not None:
            return standard
    mounted = [
        token
        for path in shared.glob(
            ".meiva-cutover-*/volume/metaharness-*/node-home/node-gateway.token"
        )
        if (token := _usable_token(path)) is not None
    ]
    if len(mounted) > 1:
        raise ValueError("multiple local Node homes found; set MEIVA_NODE_HOME")
    return mounted[0] if mounted else None


def _usable_token(path: Path) -> Path | None:
    try:
        _ = _read_token(path)
    except OSError:
        return None
    return path


def _list(client: httpx.Client, opts: _ListOptions) -> None:
    if not 1 <= opts.limit <= 200:
        raise ValueError("Node agent list --limit must be between 1 and 200")
    response = client.get(_AGENTS).raise_for_status()
    print("alias\tuuid\tnode\tharness\tgeneration")
    roster = _ROSTER.validate_json(response.content, strict=True)
    rows = [
        (
            str(row["alias"]) if "alias" in row else "-",
            row["agent"],
            row["node"],
            row["harness"],
            row["generation"],
        )
        for row in roster["agents"]
    ]
    query = opts.query.casefold()
    selected = [row for row in rows if query in "\t".join(map(str, row)).casefold()]
    for row in selected[: opts.limit]:
        print(*row, sep="\t")


def _timeline(client: httpx.Client, config: _Config, opts: _TimelineOptions) -> None:
    params = {"after_id": opts.after_id, "limit": opts.limit}
    agent = config.agent(client, opts.agent_id)
    response = client.get(
        f"{_AGENTS}/{agent}/timeline",
        params={key: val for key, val in params.items() if val is not None},
    ).raise_for_status()
    page = _TIMELINE.validate_json(response.content, strict=True)
    print(_TIMELINE.dump_json(page).decode())


def _send(client: httpx.Client, config: _Config, opts: _SendOptions) -> None:
    if opts.source != "user":
        raise ValueError("Node sends support --source user for operator chat")
    key = opts.client_message_id
    if opts.node_operation_id is not None:
        key = f"{NODE_SEND_OPERATION_PREFIX}{opts.node_operation_id}"
        print(f"meiva agents: retry with --client-message-id {key}", file=sys.stderr, flush=True)
    if key is None:
        raise ValueError(
            "supply --new-operation for a new Node chat or --client-message-id to retry"
        )
    agent = config.agent(client, opts.agent_id)
    response = client.post(
        f"{_AGENTS}/{agent}/inbox", json={"operation_key": key, "content": opts.content}
    )
    if response.status_code == 409:
        error = _NODE_ERROR.validate_json(response.content)
        if error.get("code") == "legacy_operation_fenced":
            raise ValueError("legacy operation requires reconciliation; keep its original key")
    _ = response.raise_for_status()
    receipt = _RECEIPT.validate_json(response.content, strict=True)
    if receipt["agent"] != str(agent) or receipt["operation_key"] != key:
        raise ValueError("Node gateway returned a receipt for another operation")
    print(_RECEIPT.dump_json(receipt).decode())


def runtime_arguments(argv: list[str], env: Mapping[str, str], *, user_home: Path) -> list[str]:
    if "--host-config" in {arg.partition("=")[0] for arg in argv[2:]}:
        return argv
    home = env.get("MEIVA_NODE_HOME")
    if home:
        path = Path(home).expanduser()
    elif (user_home / ".meiva/host").is_dir() or not (user_home / ".meiva-node").is_dir():
        path = user_home / ".meiva/host"
    else:
        path = user_home / ".meiva-node"
    return [*argv, "--host-config", str(_host_config_in(path))]


def _host_config_in(home: Path) -> Path:
    """host.json, or the legacy node.json while only that exists."""
    canonical = home / "host.json"
    legacy = home / "node.json"
    return canonical if canonical.exists() or not legacy.exists() else legacy


def readable_host_config(path: Path) -> Path:
    path = path.expanduser()
    if path.name != "host.json" or path.exists():
        return path
    found = _host_config_in(path.parent)
    legacy_home = Path("~/.meiva-node").expanduser()
    if not found.exists() and path.parent == Path("~/.meiva/host").expanduser():
        return _host_config_in(legacy_home)
    return found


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


def _post_host_local(
    *,
    command: str,
    host_config: Path,
    path: str,
    payload: dict[str, object],
) -> int:
    try:
        config_path = readable_host_config(host_config)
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
    if opts.clear and (opts.harness is not None or opts.reasoning_effort is not None):
        print(
            "meiva agents configure: --clear cannot be combined with runtime settings",
            file=sys.stderr,
        )
        return 1
    if not opts.clear and (opts.model is None or not opts.model.strip()):
        print("meiva agents configure: supply an explicit --model or use --clear", file=sys.stderr)
        return 1
    pin = (
        None
        if opts.clear
        else {
            "model": opts.model,
            "harness": opts.harness,
            "reasoning_effort": opts.reasoning_effort,
        }
    )
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    return _post_host_local(
        command="configure",
        host_config=opts.host_config,
        path="/host-local/agents/runtime",
        payload={"agent": agent, "override": pin},
    )


@dataclass(frozen=True)
class _ReconcileOptions:
    agent_id: int | UUID
    host_config: Path
    inbox_id: int
    generation: int
    session_id: str | None
    provider_turn_id: str | None
    dry_run: bool


def _valid_turn_selector(*, command: str, opts: _ReconcileOptions | _SettleOptions) -> bool:
    """Mirror the host's turn bounds: inbox id >= 1, placement generation >= 0 (0 is real)."""
    if opts.inbox_id >= 1 and opts.generation >= 0:
        return True
    print(
        f"meiva agents {command}: --inbox-id must be >= 1 and --generation >= 0",
        file=sys.stderr,
    )
    return False


def run_reconcile_command(args: argparse.Namespace) -> int:
    opts = options(args, _ReconcileOptions)
    if not _valid_turn_selector(command="reconcile", opts=opts):
        return 1
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    payload: dict[str, object] = {
        "agent": agent,
        "inbox_id": opts.inbox_id,
        "generation": opts.generation,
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
    generation: int
    dry_run: bool


def run_settle_command(args: argparse.Namespace) -> int:
    opts = options(args, _SettleOptions)
    if not _valid_turn_selector(command="settle", opts=opts):
        return 1
    agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
    return _post_host_local(
        command="settle",
        host_config=opts.host_config,
        path="/host-local/settle",
        payload={
            "agent": agent,
            "inbox_id": opts.inbox_id,
            "generation": opts.generation,
            "dry_run": opts.dry_run,
        },
    )


def _load_config(path: Path) -> _Config:
    config = _Config.model_validate_json(path.read_bytes())
    if any(not re.fullmatch(r"[1-9][0-9]*", alias) for alias in config.aliases):
        raise ValueError("Node aliases must be positive decimal legacy IDs")
    if len(set(config.aliases.values())) != len(config.aliases):
        raise ValueError("Node aliases must name distinct agent UUIDs")
    return config


def _connection_config(node_config: Path | None, node_token_file: Path | None) -> _Config:
    if node_config is not None:
        return _load_config(node_config)
    if node_token_file is not None:
        return _Config(url="http://127.0.0.1:8280", token_file=node_token_file)
    raise ValueError("Node gateway connection is required")


# meiva:note
# An authenticated client of the Node gateway named by `--node-config` or a discovered local token,
# for the other Node verb groups (`meiva schedules`). Configuration errors raise `ValueError` or
# `ValidationError`; the caller owns the error text.
def open_node_gateway(node_config: Path | None, node_token_file: Path | None) -> httpx.Client:
    return _open_client(_connection_config(node_config, node_token_file))


def run_node_command(args: argparse.Namespace) -> int:
    connection = options(args, _Connection)
    try:
        config = _connection_config(connection.node_config, connection.node_token_file)
        with _open_client(config) as client:
            match connection.agents_cmd:
                case "ls":
                    _list(client, options(args, _ListOptions))
                case "timeline":
                    _timeline(client, config, options(args, _TimelineOptions))
                case "send":
                    _send(client, config, options(args, _SendOptions))
                case "questions":
                    print_questions(client, config.agent, options(args, QuestionsOptions))
                case "answer":
                    return answer_questions(client, config.agent, options(args, AnswerOptions))
    except ValidationError:
        print(
            "meiva agents: invalid Node connection configuration or gateway response",
            file=sys.stderr,
        )
        return 1
    except httpx.HTTPStatusError as exc:
        print(
            f"meiva agents: Node gateway returned HTTP {exc.response.status_code}", file=sys.stderr
        )
        return 1
    except httpx.RequestError:
        print("meiva agents: Node gateway is unreachable", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"meiva agents: {exc}", file=sys.stderr)
        return 1
    return 0
