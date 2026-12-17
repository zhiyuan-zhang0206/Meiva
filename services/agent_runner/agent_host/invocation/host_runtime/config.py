from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from base.agents.incarnation.host_sdk import WorkspaceReadName
from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.status import SubscriptionAccount, SubscriptionAccountID
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.wire import decode_placement_link
from base.lm.effort import EFFORT_VOCAB
from services.agent_runner.agent_host.invocation.host_turn_types import ExternalHarnessHandoff
from services.agent_runner.host_deploy import LocalDeployConfig

from .registry_store import (
    REGISTRY_FIELDS,
    StoredRegistry,
    read_stored_registry,
    registry_database,
)

type Port = Annotated[int, Field(ge=1, le=65535)]
type HexKey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
type ScheduleID = Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
type InboxID = Annotated[int, Field(gt=0, le=MAX_SEQ)]

_PROTECTED_STATE = frozenset({"run", "state"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
_SDK_PATH = r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$"
_SCHEDULE_SECRET_ENV = TypeAdapter(dict[str, str])
_JSON_OBJECT = TypeAdapter(dict[str, object])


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


class SignedDocument(StrictJSON):
    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]

    def evidence(self) -> tuple[bytes, bytes]:
        return self.payload.encode(), bytes.fromhex(self.signature)


class LegacyAliasConfig(StrictJSON):
    source_sha256: HexKey
    document: SignedDocument


class ScheduleMessageTarget(StrictJSON):
    alias: LegacyAgentAlias
    agent: UUID7


type ScheduleMessageTargets = dict[
    ScheduleID, Annotated[list[ScheduleMessageTarget], Field(min_length=1)]
]


def _validate_schedule_targets(
    targets: ScheduleMessageTargets, approved: Mapping[str, str]
) -> None:
    if not targets.keys() <= approved.keys():
        raise ValueError("schedule message targets require an approved script")
    for entries in targets.values():
        if len({entry.alias for entry in entries}) != len(entries):
            raise ValueError("schedule message targets repeat an Agent alias")


class RouteConfig(StrictJSON):
    agent: UUID
    placement: Annotated[list[SignedDocument], Field(min_length=1)]

    def chain(self) -> Sequence[PlacementLink]:
        return tuple(decode_placement_link(*item.evidence()) for item in self.placement)


class NativeConfig(StrictJSON):
    thread_id: InboxID
    key_file: Path | None = None
    model_credentials_from_runner: bool = False
    delivery: Literal["prefix"]
    label: Annotated[str, Field(min_length=1, max_length=256)] | None = None

    @model_validator(mode="after")
    def validate_credential_source(self) -> Self:
        if self.model_credentials_from_runner == (self.key_file is not None):
            raise ValueError("Native requires one model credential source")
        return self


class WorkspaceReadConfig(StrictJSON):
    path: Path
    sha256: HexKey


class DirectoryFacts(StrictJSON):
    label: str | None
    spawner: str
    display_to_user: bool
    last_active_at: AwareDatetime
    original_machine: str | None = None


class ManagedBirthFacts(StrictJSON):
    receipt: HexKey
    parent: UUID7 | None = None
    spawner: UUID7 | None = None
    alias: LegacyAgentAlias | None = None
    label: str | None = None
    display_to_user: bool = True


class ChatBirthConfig(StrictJSON):
    label: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")] | None = None
    harness: Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]
    executable: Path
    workspace_root: Path
    node_key_file: Path
    model: Annotated[str, Field(min_length=1)] | None = None
    reasoning_effort: str | None = None

    codex_workspace_tools: bool = False
    sdk_disable: tuple[Annotated[str, Field(pattern=_SDK_PATH)], ...] = ()

    @model_validator(mode="after")
    def validate_workspace_tools(self) -> Self:
        if self.reasoning_effort is not None and self.reasoning_effort not in EFFORT_VOCAB:
            raise ValueError("Unknown child harness reasoning effort")
        if self.reasoning_effort == "ultra" and self.harness is not Harness.CODEX:
            raise ValueError("Ultra reasoning effort requires Codex")
        if self.codex_workspace_tools and self.harness is not Harness.CODEX:
            raise ValueError("Managed Codex workspace tools require a Codex birth profile")
        return self


class AgentConfig(RouteConfig):
    workspace: Path
    activate: bool
    harness: Literal[Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY] = (
        Harness.CLAUDE_CODE
    )
    native: NativeConfig | None = None
    model: Annotated[str, Field(min_length=1)] | None = None
    reasoning_effort: str | None = None
    sdk_disable: tuple[Annotated[str, Field(pattern=_SDK_PATH)], ...] = ()
    eval_isolation: bool = False
    eval_network_allowlist: tuple[Literal["web", "understand"], ...] = ()
    user_delivery_mode: Literal["naive", "prefix", "sdk"] | None = None
    harness_skip_permissions: bool = False
    external_handoff: ExternalHarnessHandoff | None = None
    migration_receipt_sha256: HexKey | None = None
    migration_references_sha256: HexKey | None = None
    blocked_history_receipt_sha256: HexKey | None = None
    codex_workspace_tools: bool = False
    antigravity_workspace_reads: dict[WorkspaceReadName, WorkspaceReadConfig] = Field(
        default_factory=dict, max_length=16
    )
    directory_source_sha256: HexKey | None = None
    directory_facts: DirectoryFacts | None = None
    directory_only: bool = False
    managed_birth: ManagedBirthFacts | None = None
    enable_schedules: bool = False
    schedule_script_digests: dict[ScheduleID, HexKey] = Field(default_factory=dict)
    schedule_message_targets: ScheduleMessageTargets = Field(default_factory=dict)

    def unavailable_policy(self) -> str | None:
        if self.user_delivery_mode == "sdk":
            return "SDK publishing and questions are unavailable on the Owner"
        if self.eval_isolation and self.harness is not Harness.MEIVA:
            return "evaluation isolation is unavailable for this external harness"
        if self.harness is Harness.MEIVA and self.harness_skip_permissions:
            return "the Owner does not bypass provider approvals"
        return None

    @field_validator("reasoning_effort")
    @classmethod
    def validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is not None and value not in EFFORT_VOCAB:
            raise ValueError("unknown owner harness reasoning effort")
        return value

    @model_validator(mode="after")
    def validate_agent_settings(self) -> Self:
        _validate_schedule_targets(self.schedule_message_targets, self.schedule_script_digests)
        if self.migration_references_sha256 is not None and self.migration_receipt_sha256 is None:
            raise ValueError("migration references require a pinned migration receipt")
        if self.harness is not Harness.CODEX and self.reasoning_effort == "ultra":
            raise ValueError("ultra reasoning effort requires Codex")
        if self.directory_source_sha256 is not None and (
            self.migration_receipt_sha256 is None or self.directory_facts is not None
        ):
            raise ValueError("imported directory facts require a pinned migration receipt")
        return self

    @model_validator(mode="after")
    def validate_external_handoff(self) -> Self:
        handoff = self.external_handoff
        if handoff is not None and (
            not self.activate
            or self.harness is Harness.MEIVA
            or self.model is None
            or self.harness.value == handoff.from_harness
            or self.chain()[-1].generation != handoff.generation
        ):
            raise ValueError(
                "An external handoff requires two different harnesses on the active placement"
            )
        return self

    @model_validator(mode="after")
    def validate_managed_tools(self) -> Self:
        if self.antigravity_workspace_reads and (
            not self.activate or self.harness is not Harness.ANTIGRAVITY
        ):
            raise ValueError("Workspace MCP reads require an active Antigravity agent")
        if self.codex_workspace_tools and (
            not self.activate
            or self.harness is not Harness.CODEX
            or self.migration_receipt_sha256 is not None
        ):
            raise ValueError("Managed workspace tools require an active non-imported Codex agent")
        return self

    @model_validator(mode="after")
    def validate_directory_profile(self) -> Self:
        if not self.directory_only:
            return self
        if self.directory_source_sha256 is None or self.migration_receipt_sha256 is None:
            raise ValueError("directory-only Agents require pinned frozen metadata and receipt")
        if any(
            (
                self.activate,
                self.enable_schedules,
                self.schedule_script_digests,
                self.schedule_message_targets,
                self.native,
                self.migration_references_sha256,
                self.blocked_history_receipt_sha256,
            )
        ):
            raise ValueError(
                "directory-only Agents cannot activate, resume, run schedules, or expose history"
            )
        return self

    @model_validator(mode="after")
    def validate_blocked_history(self) -> Self:
        if self.blocked_history_receipt_sha256 is None:
            return self
        if (
            self.migration_receipt_sha256 is None
            or self.activate
            or self.enable_schedules
            or self.schedule_script_digests
            or self.schedule_message_targets
            or self.native is not None
        ):
            raise ValueError("blocked history requires a pinned inactive import")
        chain = self.chain()
        if len(chain) != 1 or chain[0].kind is not LinkKind.ORIGIN:
            raise ValueError("blocked history requires its original signed placement")
        return self

    @model_validator(mode="after")
    def validate_native_profile(self) -> Self:
        if self.directory_only or self.blocked_history_receipt_sha256 is not None:
            return self
        if self.harness is Harness.MEIVA:
            self._require_native_launch_profile()
        elif self.native is not None:
            raise ValueError("Native launch configuration requires the Meiva harness")
        return self

    def _require_native_launch_profile(self) -> None:
        if self.native is None or self.model is None:
            raise ValueError("Native requires an explicit prefix profile and model")
        if self.enable_schedules or self.schedule_script_digests or self.schedule_message_targets:
            raise ValueError("Native prefix profile requires local checkpoint ownership")
        chain = self.chain()
        if self.migration_receipt_sha256 is None:
            if chain[0].kind not in {LinkKind.BIRTH, LinkKind.ORIGIN}:
                raise ValueError("Native requires a signed birth or original placement")
        elif len(chain) != 1 or chain[0].kind is not LinkKind.ORIGIN:
            raise ValueError("Native prefix profile requires its signed birth or pinned import")


class PeerConfig(StrictJSON):
    host: str = "127.0.0.1"
    port: Port
    node_key_file: Path
    node_key_home: Path | None = None
    cluster_token_file: Path
    endpoints: dict[str, str]
    protected_peer_network: IPv4Network | IPv6Network | None = None

    def read_enrolled_key(self, *, home: Path, owner_uid: int) -> bytes:
        return read_node_key(
            self.node_key_file, home=home, key_home=self.node_key_home, owner_uid=owner_uid
        )

    def admits_plaintext(self, address: IPv4Address | IPv6Address) -> bool:
        network = self.protected_peer_network
        return address.is_loopback or (
            network is not None
            and address in network
            and not (address.is_global or address.is_multicast or address.is_unspecified)
        )

    @model_validator(mode="before")
    @classmethod
    def require_cluster_token(cls, data: object) -> object:
        fields = data
        if isinstance(fields, dict) and "cluster_token_file" not in fields:
            raise ValueError(
                "peer.cluster_token_file is required: every peer Node authenticates with the "
                "cluster token, which scripts.host_ops.host_deploy.cutover_bootstrap provisions"
            )
        return data

    @model_validator(mode="after")
    def validate_bind(self) -> Self:
        if not self.admits_plaintext(ip_address(self.host)):
            raise ValueError(
                "Plaintext peer listener must bind to loopback or its protected peer network"
            )
        return self


class MachineSchedulesConfig(StrictJSON):
    workspace: Path
    node_key_file: Path
    script_digests: Annotated[dict[ScheduleID, HexKey], Field(min_length=1)]
    secret_env_files: dict[ScheduleID, Path] = Field(default_factory=dict)
    schedule_message_targets: ScheduleMessageTargets = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_schedule_scope(self) -> Self:
        if not self.secret_env_files.keys() <= self.script_digests.keys():
            raise ValueError("secret files require an approved machine schedule")
        _validate_schedule_targets(self.schedule_message_targets, self.script_digests)
        return self


class ClaudeBalanceSource(StrictJSON):
    account: SubscriptionAccountID
    agent: UUID


class NodeConfig(StrictJSON):
    node: str
    cluster: str
    operator_key: HexKey
    genesis_digest: HexKey
    membership: Annotated[list[SignedDocument], Field(min_length=1)]
    agents: list[AgentConfig]
    routes: list[RouteConfig] = Field(default_factory=list)
    claude: Path | None = None
    codex: Path | None = None
    antigravity: Path | None = None
    port: Port
    local_token_file: Path
    workspace_root: Path | None = None
    node_key_file: Path | None = None
    peer: PeerConfig | None = None
    machine_schedules: MachineSchedulesConfig | None = None
    machine_schedule_peer_grants: list[SignedDocument] = Field(default_factory=list)
    legacy_aliases: LegacyAliasConfig | None = None
    cluster_read: object | None = Field(default=None, exclude=True)
    subscription_balances: Annotated[tuple[SubscriptionAccount, ...], Field(max_length=16)] = ()
    claude_balance_source: ClaudeBalanceSource | None = None
    enable_sdk: bool = False
    harness_skip_permissions: bool = False
    poll_s: PositiveSeconds = 1.0
    external_mcp_issuer_url: str | None = None
    external_mcp_allow_fake_ip_webhooks: bool = False
    memory_search_uri: str | None = None
    deploy: LocalDeployConfig | None = None
    web_upstream_port: Port | None = None

    @field_validator("external_mcp_issuer_url", "memory_search_uri")
    @classmethod
    def _validate_http_url(cls, value: str | None) -> str | None:
        return validate_http_url(value)

    def effective_node_key_file(self) -> Path | None:
        return self.node_key_file or (None if self.peer is None else self.peer.node_key_file)

    def executable_for(self, harness: Harness) -> Path | None:
        if harness is Harness.CODEX:
            return self.codex
        if harness is Harness.ANTIGRAVITY:
            return self.antigravity
        if harness is Harness.CLAUDE_CODE:
            return self.claude
        return None

    def available_harnesses(self) -> tuple[str, ...]:
        return tuple(
            h.value for h in Harness if h is Harness.MEIVA or self.executable_for(h) is not None
        )

    def approved_schedule_targets(self) -> tuple[ScheduleMessageTarget, ...]:
        bindings = [entry.schedule_message_targets for entry in self.agents]
        if self.machine_schedules is not None:
            bindings.append(self.machine_schedules.schedule_message_targets)
        return tuple(
            target
            for by_schedule in bindings
            for targets in by_schedule.values()
            for target in targets
        )

    @model_validator(mode="after")
    def validate_roster(self) -> Self:
        self._validate_schedule_roster()
        ids = [parse_agent_uuid(entry.agent) for entry in (*self.agents, *self.routes)]
        if len(set(ids)) != len(ids):
            raise ValueError("agent IDs in agents and routes must be unique")
        native_threads = [entry.native.thread_id for entry in self.agents if entry.native]
        if len(set(native_threads)) != len(native_threads):
            raise ValueError("Native thread IDs on this node must be unique")
        self._validate_peer()
        return self

    @model_validator(mode="after")
    def validate_provider_roster(self) -> Self:
        if len({(entry.provider, entry.account) for entry in self.subscription_balances}) != len(
            self.subscription_balances
        ):
            raise ValueError("Subscription balance accounts must be unique")
        self._validate_claude_balance_source()
        for agent in self.agents:
            if (
                agent.activate
                and agent.native is None
                and self.executable_for(agent.harness) is None
            ):
                raise ValueError(f"{agent.harness.value} requires an executable")
        if not self.enable_sdk and any(agent.antigravity_workspace_reads for agent in self.agents):
            raise ValueError("Antigravity workspace MCP reads require the owner SDK")
        if not self.enable_sdk and any(agent.codex_workspace_tools for agent in self.agents):
            raise ValueError("Managed Codex workspace tools require the owner SDK")
        return self

    def _validate_claude_balance_source(self) -> None:
        source = self.claude_balance_source
        if source is None:
            return
        if SubscriptionAccount(provider="claude", account=source.account) not in (
            self.subscription_balances
        ):
            raise ValueError("The Claude balance source requires a configured subscription account")
        if not any(
            entry.agent == source.agent and entry.activate and entry.harness is Harness.CLAUDE_CODE
            for entry in self.agents
        ):
            raise ValueError("The Claude balance source requires an active local Claude Code Agent")

    def _validate_peer(self) -> None:
        if self.peer is not None and self.peer.port == self.port:
            raise ValueError("local and peer listeners must have distinct ports")

    @model_validator(mode="after")
    def validate_blocked_history_aliases(self) -> Self:
        if self.legacy_aliases is None and any(
            agent.blocked_history_receipt_sha256 is not None for agent in self.agents
        ):
            raise ValueError("blocked history requires the signed legacy alias inventory")
        return self

    def _validate_schedule_roster(self) -> None:
        targets = self.approved_schedule_targets()
        if targets and self.legacy_aliases is None:
            raise ValueError("schedule message targets require verified legacy aliases")
        if self.machine_schedule_peer_grants and self.peer is None:
            raise ValueError("machine schedule peer grants require the authenticated peer listener")
        local = {entry.agent for entry in self.agents}
        if any(
            item.agent not in local
            for profile in self.agents
            for entries in profile.schedule_message_targets.values()
            for item in entries
        ):
            raise ValueError("Agent schedule message targets require a configured local Agent")

    def history_receipts(self) -> dict[UUID, str]:
        return {
            entry.agent: entry.migration_receipt_sha256
            for entry in self.agents
            if entry.migration_receipt_sha256 is not None and not entry.directory_only
        }

    def history_reference_receipts(self) -> dict[UUID, str]:
        return {
            entry.agent: entry.migration_references_sha256
            for entry in self.agents
            if entry.migration_references_sha256 is not None
        }

    def blocked_history_receipts(self) -> dict[UUID, str]:
        return {
            entry.agent: entry.blocked_history_receipt_sha256
            for entry in self.agents
            if entry.blocked_history_receipt_sha256 is not None
        }

    def provider_for(self, agent: AgentConfig, *, user_home: Path) -> tuple[Path, Path]:
        if agent.harness is Harness.MEIVA:
            raise ValueError("Native has no external provider launcher")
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
            gemini = user_home / ".gemini"
            if gemini.is_symlink():
                resolved = gemini.resolve()
                if resolved.name == ".gemini":
                    return resolved.parent
            return user_home
        raise ValueError(f"Unsupported external harness: {harness}")


def read_config(path: Path, *, home: Path) -> NodeConfig:
    """The node configuration: the `host.json` bootstrap plus the Agent registry in host.db.

    Before this home imports its registry, a full legacy `host.json` is the whole configuration.
    After the import, registry fields still present in `host.json` are import input only.
    """
    raw = read_host_json(path, home=home)
    stored = read_stored_registry(registry_database(home))
    if stored is None:
        if not is_full_host_json(raw):
            raise ValueError("host.json is a node bootstrap but host.db has no Agent registry")
        return NodeConfig.model_validate_json(raw)
    return NodeConfig.model_validate_json(compose_node_json(node_bootstrap(raw), stored))


def read_host_json(path: Path, *, home: Path) -> bytes:
    return _file_in_home(path, home).read_bytes()


def node_bootstrap(raw: bytes) -> dict[str, object]:
    """The `host.json` fields that stay in the file once the registry lives in host.db."""
    document = _json_object(raw)
    return {key: value for key, value in document.items() if key not in REGISTRY_FIELDS}


def is_full_host_json(raw: bytes) -> bool:
    return "agents" in _json_object(raw)


def compose_node_json(bootstrap: dict[str, object], stored: StoredRegistry) -> str:
    if bootstrap.keys() & set(REGISTRY_FIELDS):
        raise ValueError("a node bootstrap cannot carry Agent registry fields")
    parts = [
        f'"agents":[{",".join(stored.entries["configured"])}]',
        f'"routes":[{",".join(stored.entries["route"])}]',
        *(f"{json.dumps(name)}:{body}" for name, body in sorted(stored.documents.items())),
    ]
    head = json.dumps(bootstrap)[1:-1]
    return "{" + ",".join(part for part in (head, *parts) if part) + "}"


def _json_object(raw: bytes) -> dict[str, object]:
    document = _JSON_OBJECT.validate_json(raw)
    return dict(document)


def read_local_token(path: Path, *, home: Path) -> str:
    token = _read_private_file(path, home=home).decode("ascii").strip()
    if _TOKEN.fullmatch(token) is None:
        raise ValueError("local token must be 32 to 256 URL-safe characters")
    return token


def read_node_key(
    path: Path,
    *,
    home: Path,
    key_home: Path | None = None,
    owner_uid: int | None = None,
) -> bytes:
    if key_home is None:
        raw = _read_private_file(path, home=home)
    else:
        raw = _read_enrolled_node_key(path, home=home, key_home=key_home, owner_uid=owner_uid)
    key = raw.decode("ascii").strip()
    if re.fullmatch(r"[0-9a-f]{64}", key) is None:
        raise ValueError("node key file must contain 32 bytes as lowercase hexadecimal")
    return bytes.fromhex(key)


def _read_enrolled_node_key(
    path: Path, *, home: Path, key_home: Path, owner_uid: int | None
) -> bytes:
    directory = require_directory(key_home)
    info = directory.stat()
    if (
        owner_uid is None
        or directory != key_home
        or directory.is_relative_to(home)
        or home.is_relative_to(directory)
        or info.st_uid != owner_uid
        or stat.S_IMODE(info.st_mode) != 0o700
        or path != directory / "node-key.hex"
    ):
        raise ValueError("enrolled node key requires a separate private custody directory")
    return _read_private_file(
        path, home=directory, max_bytes=65, owner_uid=owner_uid, exact_mode=0o600
    )


def read_schedule_secret_env(path: Path, *, home: Path, owner_uid: int) -> dict[str, str]:
    raw = _read_private_file(path, home=home, max_bytes=64 * 1024, owner_uid=owner_uid)
    result = _SCHEDULE_SECRET_ENV.validate_json(raw, strict=True)
    if any("\x00" in value for value in result.values()):
        raise ValueError("schedule secret environment contains an invalid value")
    return result


def read_native_model_key(path: Path, *, home: Path) -> str:
    key = _read_private_file(path, home=home).decode("ascii").strip()
    if not key or not key.isprintable() or any(character.isspace() for character in key):
        raise ValueError("Native model key file must contain one private credential")
    return key


def require_directory(path: Path) -> Path:
    if not path.is_absolute() or not path.is_dir():
        raise ValueError(f"an existing absolute directory is required: {path}")
    return path.resolve()


def require_external_directory(
    path: Path, *, home: Path, allow_parent_of_home: bool = False
) -> Path:
    directory = require_directory(path)
    if any(
        directory.is_relative_to(home / name)
        or (not allow_parent_of_home and (home / name).is_relative_to(directory))
        for name in _PROTECTED_STATE
    ):
        raise ValueError("workspace and provider files must be separate from authority state")
    return directory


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
