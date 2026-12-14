from __future__ import annotations

import argparse
import ipaddress
import os
import re
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias
from base.host.boundary.options import options, raw
from base.host.net.auth import bearer_header
from base.paths.home import home_from_env

_AGENTS = "/api/node/agents"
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
    agents_cmd: Literal["ls", "timeline", "send"]


@dataclass(frozen=True)
class _ListOptions:
    display_to_user: bool | None
    query: str
    before_id: int | None
    limit: int


@dataclass(frozen=True)
class _TimelineOptions:
    agent_id: int | UUID
    before_seq: str | None
    epoch: str | None
    after_id: int | None
    limit: int | None


@dataclass(frozen=True)
class _SendOptions:
    agent_id: int | UUID
    source: str
    content: str
    tail_file: str | None
    completion: bool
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


def select_agent_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    node_token_file: Path | None,
    commands: set[str],
) -> None:
    if raw(args, "cmd") != "agents" or raw(args, "agents_cmd") == "configure":
        return
    if raw(args, "node_config") is not None or node_token_file is not None:
        if raw(args, "agents_cmd") not in commands:
            parser.error("--node-config supports agents ls, send and timeline")
        args.node_token_file = node_token_file
        args.func = run_node_command
    elif (
        isinstance(getattr(args, "agent_id", None), UUID)
        or getattr(args, "after_id", None) is not None
    ):
        parser.error("UUID targets and --after-id require a Node connection")


def discover_node_token(
    env: Mapping[str, str], *, user_home: Path, shared: Path = Path("/Users/Shared")
) -> Path | None:
    if not (home_from_env(env, user_home=user_home) / "run/meiva-root/stand-down.json").is_file():
        return None
    configured = env.get("MEIVA_NODE_HOME")
    if configured:
        home = user_home / configured[2:] if configured.startswith("~/") else Path(configured)
        return _usable_token(home / "node-gateway.token")
    standard = _usable_token(user_home / ".meiva-node/node-gateway.token")
    if standard is not None:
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
    if opts.display_to_user is not None or opts.before_id is not None:
        raise ValueError("Node agent lists support --query and --limit")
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
    if opts.before_seq is not None or opts.epoch is not None:
        raise ValueError("Node timelines page forward with --after-id")
    params = {"after_id": opts.after_id, "limit": opts.limit}
    agent = config.agent(client, opts.agent_id)
    response = client.get(
        f"{_AGENTS}/{agent}/timeline",
        params={key: val for key, val in params.items() if val is not None},
    ).raise_for_status()
    page = _TIMELINE.validate_json(response.content, strict=True)
    print(_TIMELINE.dump_json(page).decode())


def _send(client: httpx.Client, config: _Config, opts: _SendOptions) -> None:
    if opts.source != "user" or opts.tail_file is not None or opts.completion:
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


def add_runtime_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], target: Callable[[str], int | UUID]
) -> None:
    parser = sub.add_parser(
        "configure", help="change the local Agent Host runtime for subsequent turns"
    )
    _ = parser.add_argument("agent_id", type=target)
    _ = parser.add_argument(
        "--owner-config",
        type=Path,
        default=Path("~/.meiva-node/node.json"),
        help="local Agent Host node.json used to find its loopback port and credential",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    _ = action.add_argument("--model", help="explicit provider model")
    _ = action.add_argument("--clear", action="store_true", help="restore the birth configuration")
    _ = parser.add_argument("--harness", choices=["codex", "claude_code", "antigravity"])
    _ = parser.add_argument("--reasoning-effort")
    parser.set_defaults(func=run_runtime_command)


def runtime_arguments(argv: list[str], env: Mapping[str, str], *, user_home: Path) -> list[str]:
    if "--owner-config" in {arg.partition("=")[0] for arg in argv[2:]}:
        return argv
    home = env.get("MEIVA_NODE_HOME")
    path = Path(home).expanduser() if home else user_home / ".meiva-node"
    return [*argv, "--owner-config", str(path / "node.json")]


class _OwnerConfig(BaseModel):
    port: int = Field(gt=0, le=65535)
    local_token_file: Path


@dataclass(frozen=True)
class _RuntimeOptions:
    agent_id: int | UUID
    owner_config: Path
    model: str | None
    harness: str | None
    reasoning_effort: str | None
    clear: bool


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
    try:
        owner = _OwnerConfig.model_validate_json(opts.owner_config.expanduser().read_bytes())
        config = _Config(url=f"http://127.0.0.1:{owner.port}", token_file=owner.local_token_file)
        agent = str(opts.agent_id) if isinstance(opts.agent_id, UUID) else opts.agent_id
        with _open_client(config) as client:
            response = client.post(
                "/owner-local/agents/runtime", json={"agent": agent, "override": pin}
            )
        if response.is_error:
            error = _NODE_ERROR.validate_json(response.content).get("error")
            print(
                f"meiva agents configure: Agent Host HTTP {response.status_code} ({error})",
                file=sys.stderr,
            )
            return 1
        print(response.text)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"meiva agents configure: {exc}", file=sys.stderr)
        return 1
    return 0


def _load_config(path: Path) -> _Config:
    config = _Config.model_validate_json(path.read_bytes())
    if any(not re.fullmatch(r"[1-9][0-9]*", alias) for alias in config.aliases):
        raise ValueError("Node aliases must be positive decimal legacy IDs")
    if len(set(config.aliases.values())) != len(config.aliases):
        raise ValueError("Node aliases must name distinct agent UUIDs")
    return config


def _connection_config(connection: _Connection) -> _Config:
    if connection.node_config is not None:
        return _load_config(connection.node_config)
    if connection.node_token_file is not None:
        return _Config(url="http://127.0.0.1:8280", token_file=connection.node_token_file)
    raise ValueError("Node gateway connection is required")


def run_node_command(args: argparse.Namespace) -> int:
    connection = options(args, _Connection)
    try:
        config = _connection_config(connection)
        with _open_client(config) as client:
            match connection.agents_cmd:
                case "ls":
                    _list(client, options(args, _ListOptions))
                case "timeline":
                    _timeline(client, config, options(args, _TimelineOptions))
                case "send":
                    _send(client, config, options(args, _SendOptions))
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
