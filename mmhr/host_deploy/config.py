from __future__ import annotations

from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Annotated, Final, LiteralString, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from base.api_contracts.host.transport.supervisor.root import DEFAULT_ROOT_PORT
from base.host.env.credential_contract import CREDENTIAL_NAMES
from base.host.env.port_table import FIXED_PORTS
from base.host.env.processes import NETWORK_PROXY_KEYS
from base.host.net.predicates import admits_plaintext_peer
from base.paths.home import home_from_env
from mmhr.host.net.browser_origins import parse_node_browser_origin

type Port = Annotated[int, Field(ge=1, le=65535)]
type PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]

DEFAULT_EXTRA_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
DEFAULT_BROWSER_PORT: Final[int] = 8280
DEFAULT_WEB_PORT: Final[int] = 8290
DEFAULT_EMBED_TIMEOUT_S: Final[float] = 60.0


_RULE: Final = "rule"
# Those whose text says no more than a fixed sentence and a position.
_TOLD_IN_FULL: Final = frozenset({_RULE, "json_invalid"})


def rule(text: LiteralString) -> PydanticCustomError:
    """What a validator raises for a rule of ours: a fixed text, which cannot hold the value."""
    return PydanticCustomError(_RULE, text)


def refused_fields(error: ValidationError) -> str:
    """The fields that were refused and why, on one line and without what they held: a proxy address
    may carry a password, and this is shown, logged and sent to other hosts."""
    return "; ".join(
        f"{'.'.join(str(part) for part in one['loc']) or 'the document'}: "
        + (one["msg"] if one["type"] in _TOLD_IN_FULL else one["type"])
        for one in error.errors(include_url=False, include_context=False, include_input=False)
    )


def _require_abs_path(value: Path | None) -> Path | None:
    if value is not None and not value.is_absolute():
        raise rule("must be an absolute path")
    return value


def _require_non_empty(value: str, *, field_name: str) -> str:
    if not value.strip() or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)


class HostUnitConfig(_Strict):
    """The host unit's launch values and browser listener configuration."""

    browser_origins: tuple[str, ...] = ()
    browser_session_db: Path
    browser_tls_cert_file: Path | None = None
    browser_tls_key_file: Path | None = None

    @field_validator("browser_origins")
    @classmethod
    def _validate_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        origins = tuple(parse_node_browser_origin(entry)[0] for entry in value)
        if len(set(origins)) != len(origins):
            raise ValueError(f"browser origins must not repeat an origin: {list(origins)}")
        return origins

    @field_validator("browser_session_db", "browser_tls_cert_file", "browser_tls_key_file")
    @classmethod
    def _validate_paths(cls, value: Path | None) -> Path | None:
        return _require_abs_path(value)

    @model_validator(mode="after")
    def _validate_tls_pair(self) -> Self:
        if (self.browser_tls_cert_file is None) != (self.browser_tls_key_file is None):
            raise rule("browser_tls_cert_file and browser_tls_key_file must be set together")
        return self


class SidecarDeployConfig(_Strict):
    """Common per-sidecar launch values; `python_bin` overrides `deploy.python_bin`."""

    python_bin: Path | None = None

    @field_validator("python_bin")
    @classmethod
    def _validate_python(cls, value: Path | None) -> Path | None:
        return _require_abs_path(value)


class MemoryIndexerSidecarConfig(SidecarDeployConfig):
    """Memory-indexer launch values; uses remote Gemini Embedding 2."""

    health_port: Port = FIXED_PORTS["memory_indexer"]
    memory_dir: Path
    embed_timeout: PositiveSeconds = DEFAULT_EMBED_TIMEOUT_S

    @field_validator("memory_dir")
    @classmethod
    def _validate_memory_dir(cls, value: Path) -> Path:
        _ = _require_abs_path(value)
        return value


class MemorySearchSidecarConfig(SidecarDeployConfig):
    """Memory-search launch values; embeds queries with remote Gemini Embedding 2."""

    data_dir: Path
    bind_host: str = "127.0.0.1"
    require_auth: bool = False
    protected_peer_network: str | None = None
    embedding_timeout: PositiveSeconds | None = None

    @field_validator("data_dir")
    @classmethod
    def _validate_data_dir(cls, value: Path) -> Path:
        _ = _require_abs_path(value)
        return value

    @field_validator("bind_host")
    @classmethod
    def _validate_bind_host(cls, value: str) -> str:
        text = _require_non_empty(value, field_name="memory-search bind_host")
        _ = ip_address(text)
        return text

    @field_validator("protected_peer_network")
    @classmethod
    def _validate_protected_peer_network(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = _require_non_empty(value, field_name="memory-search protected_peer_network")
        return str(ip_network(text, strict=False))

    @model_validator(mode="after")
    def _validate_shared_mode(self) -> Self:
        address = ip_address(self.bind_host)
        network = (
            None
            if self.protected_peer_network is None
            else ip_network(self.protected_peer_network, strict=False)
        )
        if not admits_plaintext_peer(address, network):
            raise rule("memory-search bind_host must be loopback or inside protected_peer_network")
        effective = (
            address.ipv4_mapped
            if address.version == 6 and address.ipv4_mapped is not None
            else address
        )
        if not effective.is_loopback and not self.require_auth:
            raise rule("non-loopback memory-search sidecar must set require_auth=True")
        return self


class SidecarsConfig(_Strict):
    """The sidecars a host runs: each one that has a value here.

    `null` turns off one that is on by default. The memory sidecars are off by default, since each
    needs its own launch values.
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, populate_by_name=True, serialize_by_alias=True
    )

    browser: SidecarDeployConfig | None = Field(default_factory=SidecarDeployConfig)
    computer_mcp: SidecarDeployConfig | None = Field(
        default_factory=SidecarDeployConfig, alias="computer-mcp"
    )
    mcp_daemon: SidecarDeployConfig | None = Field(
        default_factory=SidecarDeployConfig, alias="mcp-daemon"
    )
    pty_sessions: SidecarDeployConfig | None = Field(
        default_factory=SidecarDeployConfig, alias="pty-sessions"
    )
    memory_indexer: MemoryIndexerSidecarConfig | None = Field(default=None, alias="memory-indexer")
    memory_search: MemorySearchSidecarConfig | None = Field(default=None, alias="memory-search")


class LocalDeployConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    python_bin: Path
    uv_bin: Path
    node_bin: Path | None = None
    pnpm_bin: Path | None = None
    host_label: Annotated[str, Field(min_length=1)]
    web_label: Annotated[str, Field(min_length=1)] | None = None
    browser_port: Port = DEFAULT_BROWSER_PORT
    web_port: Port = DEFAULT_WEB_PORT
    root_port: Port = DEFAULT_ROOT_PORT
    keep_releases: Annotated[int, Field(ge=1, le=20)] = 2
    min_free_mb: Annotated[int, Field(ge=128)] = 2048
    uv_cache_dir: Path | None = None
    pnpm_store_path: Path | None = None
    health_timeout_s: PositiveSeconds = 30.0
    web_health_timeout_s: PositiveSeconds = 30.0
    drain_timeout_s: PositiveSeconds = 120.0
    extra_path: Annotated[str, Field(min_length=1)] = DEFAULT_EXTRA_PATH
    host: HostUnitConfig
    meiva_home: Path | None = None
    env: dict[str, str] = Field(default_factory=dict)
    sidecars: SidecarsConfig = Field(default_factory=SidecarsConfig)

    @field_validator("python_bin", "uv_bin")
    @classmethod
    def _validate_required_bin(cls, value: Path) -> Path:
        _ = _require_abs_path(value)
        return value

    @field_validator("node_bin", "pnpm_bin", "uv_cache_dir", "pnpm_store_path", "meiva_home")
    @classmethod
    def _validate_optional_path(cls, value: Path | None) -> Path | None:
        return _require_abs_path(value)

    @field_validator("extra_path")
    @classmethod
    def _validate_extra_path(cls, value: str) -> str:
        parts = value.split(":")
        if any(not part or not Path(part).is_absolute() for part in parts):
            raise rule("extra_path entries must be absolute paths")
        return value

    @field_validator("env")
    @classmethod
    def _validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        for key, raw in value.items():
            if key not in NETWORK_PROXY_KEYS:
                if key in CREDENTIAL_NAMES:
                    raise rule("deploy.env must not carry a credential name")
                raise rule("deploy.env only accepts network proxy keys")
            if not raw.strip() or raw != raw.strip() or "\n" in raw or "\r" in raw:
                raise rule("every value in deploy.env must be a non-empty single-line string")
        return value

    @model_validator(mode="after")
    def _validate_web_tools(self) -> Self:
        if self.web_label is not None and (self.node_bin is None or self.pnpm_bin is None):
            raise rule("web_label requires node_bin and pnpm_bin")
        return self

    @model_validator(mode="after")
    def _validate_distinct_ports(self) -> Self:
        if self.root_port in (self.browser_port, self.web_port):
            raise rule("root_port must be distinct from browser_port and web_port")
        if self.web_port == self.browser_port:
            raise rule("web_port must be distinct from browser_port")
        return self

    def meiva_home_for(self, *, user_home: Path) -> Path:
        """The Meiva home this deploy config coordinates; default is the Meiva data path for the account."""
        return (
            self.meiva_home
            if self.meiva_home is not None
            else home_from_env({}, user_home=user_home)
        )
