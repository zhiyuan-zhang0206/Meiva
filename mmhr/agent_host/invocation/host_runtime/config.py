from __future__ import annotations

import os
import re
import stat
from collections.abc import Collection
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    UUID7,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.api_contracts.host.transport.status import (
    SUBSCRIPTION_ACCOUNT_KEY_PREFIXES,
    SubscriptionAccountID,
    SubscriptionProvider,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.identity import parse_agent_uuid
from base.api_contracts.runtime.events import MAX_SEQ
from base.db.sqlite.schema import DEFAULT_POOL_MAX_CONNECTIONS
from base.host.env.credentials import relative_credentials_path
from base.paths import agent_workspace_path
from mmhr.agent_host.invocation.hosted.rows import ENTRY_HARNESS, Runner
from mmhr.host_deploy import LocalDeployConfig
from mmhr.host_deploy.config import rule

from .host_json import host_json_document, host_json_model
from .registry_store import (
    StoredRegistry,
    read_stored_registry,
    registry_database,
)

type Port = Annotated[int, Field(ge=1, le=65535)]
type PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
type InboxID = Annotated[int, Field(gt=0, le=MAX_SEQ)]
# At 3 open files per connection, 2048 connections leave 4096 of the 10240 files that the Host asks
# for (`DAEMON_FD_LIMIT`) to everything else.
type WritePoolSize = Annotated[int, Field(ge=1, le=2048)]
type SessionCount = Annotated[int, Field(ge=0)]
type HostName = Annotated[str, Field(min_length=1)]

_PROTECTED_STATE = frozenset({"run", "state"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")


def validate_http_url(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = value.strip().rstrip("/")
    parsed = urlsplit(trimmed)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must be a valid http:// or https:// URL")
    return trimmed


class StrictJSON(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MeivaHarnessProfile(StrictJSON):
    model_config = ConfigDict(frozen=True)

    thread_id: InboxID | None = None
    """Only for an Agent born with a number-keyed thread; unset keys the thread by UUID."""
    delivery: Literal["prefix"]


class ChatBirthConfig(StrictJSON):
    label: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")] | None = None
    harness: Harness
    executable: Path
    model: Annotated[str, Field(min_length=1)] | None = None
    reasoning_effort: str | None = None

    @model_validator(mode="after")
    def validate_reasoning_effort(self) -> Self:
        if self.reasoning_effort is not None and self.reasoning_effort not in EFFORT_VOCAB:
            raise ValueError("Unknown child harness reasoning effort")
        if self.reasoning_effort == "ultra" and self.harness is not Harness.CODEX:
            raise ValueError("Ultra reasoning effort requires Codex")
        return self


class Move(StrictJSON):
    """A move of this Agent to another Host that is committed and not yet finished here."""

    model_config = ConfigDict(frozen=True)

    transfer_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    target: HostName
    message: str


class ForkOrigin(StrictJSON):
    """Source lineage and provider session reference recorded when an Agent is forked."""

    model_config = ConfigDict(frozen=True)

    source_agent: UUID7
    source_harness: Literal[Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]
    source_session_id: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class AgentConfig(StrictJSON):
    """One Agent on this host. `parent` is the caller that created it, on any host; `label` and
    `display_to_user` are what it was born with, and the user's own label or view overrides them."""

    model_config = ConfigDict(frozen=True)

    agent: UUID
    activate: bool
    harness: Literal[Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY] = (
        ENTRY_HARNESS
    )
    runner: Runner = Runner.HOST
    parent: UUID7 | None = None
    nested_under: UUID7 | None = None
    """The Agent the user put this one under, on any host; `parent` stays the birth record."""
    label: str | None = None
    display_to_user: bool = True
    meiva_harness: MeivaHarnessProfile | None = None
    model: Annotated[str, Field(min_length=1)] | None = None
    reasoning_effort: str | None = None
    moving: Move | None = None
    """Set from the moment a move is committed: the Agent takes no writes and runs no turns here."""
    fork_origin: ForkOrigin | None = None
    """Source lineage when this Agent was forked from another Agent."""

    @field_validator("reasoning_effort")
    @classmethod
    def validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is not None and value not in EFFORT_VOCAB:
            raise ValueError("unknown host harness reasoning effort")
        return value

    @model_validator(mode="after")
    def validate_agent_settings(self) -> Self:
        if self.harness is not Harness.CODEX and self.reasoning_effort == "ultra":
            raise ValueError("ultra reasoning effort requires Codex")
        return self

    @model_validator(mode="after")
    def validate_meiva_harness_profile(self) -> Self:
        if self.harness is Harness.MEIVA:
            self._require_meiva_harness_launch_profile()
        elif self.meiva_harness is not None:
            raise ValueError("Meiva Harness launch configuration requires harness 'meiva'")
        return self

    @model_validator(mode="after")
    def validate_fork_origin(self) -> Self:
        origin = self.fork_origin
        if origin is None:
            return self
        if origin.source_agent == self.agent:
            raise ValueError("Agent cannot be forked from itself")
        if origin.source_harness is not self.harness:
            raise ValueError("fork_origin harness must match the forked Agent's birth harness")
        if self.harness is not Harness.MEIVA and origin.source_session_id is None:
            raise ValueError("External harness fork requires source_session_id")
        return self

    @property
    def meiva_thread_id(self) -> str:
        """Key of this Agent's Meiva Harness checkpoints."""
        recorded = None if self.meiva_harness is None else self.meiva_harness.thread_id
        return str(self.agent) if recorded is None else str(recorded)

    def _require_meiva_harness_launch_profile(self) -> None:
        if self.meiva_harness is None or self.model is None:
            raise ValueError("Meiva Harness requires an explicit prefix profile and model")


class NodeConfig(StrictJSON):
    """The `host.json` node bootstrap: strict, closed, and independent of host.db."""

    node: str
    cluster: str
    port: Port
    credentials_file: Path | None = None
    meiva_harness_executable: Path | None = None
    claude: Path | None = None
    codex: Path | None = None
    antigravity: Path | None = None
    subscription_account_aliases: dict[SubscriptionProvider, SubscriptionAccountID] = Field(
        default_factory=dict
    )
    enable_sdk: bool = False
    harness_skip_permissions: bool = False
    harness_keep_open: dict[Harness, SessionCount] = Field(default_factory=dict)
    """How many sessions of a harness stay open past the idle limit, so that the next message does
    not wait for its CLI to start. Each is one more idle process; a harness not named keeps none."""
    # How soon a side service that failed is started again; each further failure doubles it.
    poll_s: PositiveSeconds = 1.0
    write_pool_max_connections: WritePoolSize = DEFAULT_POOL_MAX_CONNECTIONS
    """How many `agent.db` files the Host keeps open for writing. Below the number of Agents that
    write at the same time, writes slow down sharply; lower it where few open files are allowed."""
    external_mcp_issuer_url: str | None = None
    external_mcp_allow_fake_ip_webhooks: bool = False
    memory_search_uri: str | None = None
    deploy: LocalDeployConfig | None = None

    @field_validator("external_mcp_issuer_url", "memory_search_uri")
    @classmethod
    def _validate_http_url(cls, value: str | None) -> str | None:
        return validate_http_url(value)

    @field_validator("meiva_harness_executable")
    @classmethod
    def _validate_meiva_harness_executable(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise rule("must be an absolute path")
        return value

    @field_validator("credentials_file")
    @classmethod
    def _validate_credentials_file(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        return relative_credentials_path(value)

    @field_validator("subscription_account_aliases")
    @classmethod
    def _validate_subscription_aliases(
        cls, aliases: dict[SubscriptionProvider, SubscriptionAccountID]
    ) -> dict[SubscriptionProvider, SubscriptionAccountID]:
        if any(alias.startswith(SUBSCRIPTION_ACCOUNT_KEY_PREFIXES) for alias in aliases.values()):
            raise ValueError("Subscription account aliases cannot start with 'id-' or 'host-'")
        return aliases

    @property
    def has_shared_browser(self) -> bool:
        """Whether this node's deployment runs the shared Chrome's service."""
        return self.deploy is not None and self.deploy.sidecars.browser is not None

    @property
    def has_computer_service(self) -> bool:
        return self.deploy is not None and self.deploy.sidecars.computer_mcp is not None

    def executable_for(self, harness: Harness) -> Path | None:
        return {
            Harness.MEIVA: self.meiva_harness_executable,
            Harness.CODEX: self.codex,
            Harness.ANTIGRAVITY: self.antigravity,
            Harness.CLAUDE_CODE: self.claude,
        }[harness]

    def available_harnesses(self) -> tuple[str, ...]:
        return tuple(
            h.value
            for h in Harness
            if (path := self.executable_for(h)) is not None
            and (h is not Harness.MEIVA or (path.is_file() and os.access(path, os.X_OK)))
        )

    def check_agents(self, agents: Collection[AgentConfig]) -> None:
        """Refuse Agents that this node cannot have together, or cannot run."""
        if len({parse_agent_uuid(entry.agent) for entry in agents}) != len(agents):
            raise ValueError("agent IDs must be unique")
        threads = [
            entry.meiva_harness.thread_id
            for entry in agents
            if entry.meiva_harness is not None and entry.meiva_harness.thread_id is not None
        ]
        if len(set(threads)) != len(threads):
            raise ValueError("Meiva Harness thread IDs on this node must be unique")
        for entry in agents:
            if (
                entry.activate
                and (entry.harness is Harness.MEIVA or entry.runner is not Runner.CLOUD)
                and self.executable_for(entry.harness) is None
            ):
                raise ValueError(f"{entry.harness.value} requires an executable")

    def provider_for(self, agent: AgentConfig, *, user_home: Path) -> tuple[Path, Path]:
        if agent.harness is Harness.MEIVA:
            raise ValueError("Meiva Harness has no external provider launcher")
        executable = self.executable_for(agent.harness)
        if executable is None:
            raise ValueError(f"{agent.harness.value} requires an executable")
        return executable, self.default_external_provider_home(agent.harness.value, user_home)

    @staticmethod
    def default_external_provider_home(harness: str, user_home: Path) -> Path:
        if harness == Harness.CLAUDE_CODE.value:
            return (user_home / ".claude").resolve()
        if harness == Harness.CODEX.value:
            return (user_home / ".codex").resolve()
        if harness == Harness.ANTIGRAVITY.value:
            return user_home
        raise ValueError(f"Unsupported external harness: {harness}")


class HostConfig(NodeConfig):
    """The `host.json` bootstrap with the Agents of the registry, checked together. The running Host
    keeps no such document: it has the bootstrap, and its `HostRegistry` holds the Agents."""

    agents: list[AgentConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_agents(self) -> Self:
        self.check_agents(self.agents)
        return self


def read_bootstrap_config(path: Path, *, home: Path) -> NodeConfig:
    """Read the strict, closed `host.json` node bootstrap; the registry lives in host.db."""
    raw = read_host_json(path, home=home)
    document = host_json_document(raw, home=home)
    _ = document.pop("peer", None)
    return host_json_model(NodeConfig, document, path=path)


def read_config(path: Path, *, home: Path) -> HostConfig:
    """What a stopped node is configured as: its bootstrap and its seeded host.db registry."""
    bootstrap = read_bootstrap_config(path, home=home)
    stored = read_stored_registry(registry_database(home))
    if stored is None:
        raise ValueError("host.db has no Agent registry; seed the node's registry first")
    return HostConfig.model_validate_json(compose_node_json(bootstrap, stored))


def compose_node_json(bootstrap: NodeConfig, stored: StoredRegistry) -> str:
    head = bootstrap.model_dump_json(exclude_unset=True)[1:-1]
    agents = f'"agents":[{",".join(stored.entries)}]'
    return "{" + ",".join(part for part in (head, agents) if part) + "}"


def read_host_json(path: Path, *, home: Path) -> bytes:
    """The raw `host.json`. The running host only reads it."""
    return _file_in_home(path, home).read_bytes()


def digest_local_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


def read_local_token(path: Path, *, home: Path) -> str:
    token = _read_private_file(path, home=home).decode("ascii").strip()
    if _TOKEN.fullmatch(token) is None:
        raise ValueError(f"{path.name} must be 32 to 256 URL-safe characters")
    return token


def require_directory(path: Path) -> Path:
    if not path.is_absolute() or not path.is_dir():
        raise ValueError(f"an existing absolute directory is required: {path}")
    return path.resolve()


def reject_protected_state(path: Path, *, home: Path, allow_parent_of_home: bool = False) -> None:
    if any(
        path.is_relative_to(home / name)
        or (not allow_parent_of_home and (home / name).is_relative_to(path))
        for name in _PROTECTED_STATE
    ):
        raise ValueError("workspace and provider files must be separate from authority state")


def require_external_directory(
    path: Path, *, home: Path, allow_parent_of_home: bool = False
) -> Path:
    directory = require_directory(path)
    reject_protected_state(directory, home=home, allow_parent_of_home=allow_parent_of_home)
    return directory


def require_workspace(meiva_home: Path, agent: UUID, *, host_home: Path) -> Path:
    workspace = agent_workspace_path(meiva_home, agent)
    if require_external_directory(workspace, home=host_home) != workspace:
        raise ValueError(f"Agent workspace must be a canonical directory: {workspace}")
    return workspace


def require_executable(path: Path) -> Path:
    if not path.is_absolute() or not path.is_file() or not (path.stat().st_mode & 0o111):
        raise ValueError(f"an existing absolute executable file is required: {path}")
    return path.resolve()


def _file_in_home(path: Path, home: Path) -> Path:
    resolved = path.resolve(strict=True)
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not resolved.is_relative_to(home)
        or not resolved.is_file()
    ):
        raise ValueError(f"file must be a canonical absolute path within the explicit home: {path}")
    return resolved


def _read_private_file(
    path: Path,
    *,
    home: Path,
    max_bytes: int = 1024,
    owner_uid: int | None = None,
    exact_mode: int | None = None,
) -> bytes:
    source = _file_in_home(path, home)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError(f"credential file must be private to its owner: {path}")
        if exact_mode is not None and stat.S_IMODE(info.st_mode) != exact_mode:
            raise ValueError(f"credential file must have its configured private mode: {path}")
        if owner_uid is not None and info.st_uid != owner_uid:
            raise ValueError(f"credential file must belong to the node process user: {path}")
        data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"credential file is too large: {path}")
        return data
