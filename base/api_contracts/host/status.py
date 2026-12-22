"""Machine-status API contract — the roster row the gateway serves and the CLI
renders.

The shared status contracts live here so both ends of the wire name one type:
the browser Status panel and CLI thin clients validate against these models.
Browser-specific usage and statistics rows live in
`base.api_contracts.web.statistics`.
"""

from datetime import datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import UnavailableHosts
from base.api_contracts.web.statistics import StatsTokens

type LiveHostState = Literal["responding", "unavailable", "unverified"]


class LiveHostPeerObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    state: LiveHostState
    harnesses: tuple[Harness, ...] = ()


class LiveHostStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    observed_at: AwareDatetime
    peers: tuple[LiveHostPeerObservation, ...]
    unavailable_hosts: UnavailableHosts

    @model_validator(mode="after")
    def validate_nodes(self) -> Self:
        names = {peer.node for peer in self.peers}
        if not self.node or self.node in names or "" in names or len(names) != len(self.peers):
            raise ValueError("Host status requires unique enrolled Nodes")
        return self


type HostUsageWindow = Literal[0, 1, 6, 24, 72, 168, 720]
HOST_USAGE_WINDOWS: tuple[int, ...] = (0, 1, 6, 24, 72, 168, 720)


class HostUsageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hours: HostUsageWindow


class HostTurnActivity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agents: int
    started: int
    completed: int
    failed: int


class HostAttentionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    switches: Annotated[int, Field(ge=0)]
    looks: Annotated[int, Field(ge=0)]
    glances: Annotated[int, Field(ge=0)]
    looks_without_message: Annotated[int, Field(ge=0)]
    focused_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    mean_look_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None
    quiet_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None
    messages: Annotated[int, Field(ge=0)]


class LiveHostUsage(BaseModel):
    unavailable_hosts: UnavailableHosts

    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Literal["live_host_usage"] = "live_host_usage"
    node: str
    as_of: AwareDatetime
    window_hours: HostUsageWindow
    recording_since: AwareDatetime
    activity: HostTurnActivity | None
    running: int
    tokens: StatsTokens | None = None
    cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    subscription_cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    openai_cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    anthropic_cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    google_cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    attention: HostAttentionSummary | None = None


type SubscriptionProvider = Literal["codex", "claude", "antigravity"]
type SubscriptionAccountID = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]
SUBSCRIPTION_ACCOUNT_KEY_PREFIXES = ("id-", "host-")
SUBSCRIPTION_PROBE_REFRESH_AGE = timedelta(minutes=5)


def subscription_account_key(value: str, *, kind: Literal["email", "user", "host"]) -> str:
    """Turn a provider identity or a Host name into a scoped opaque account key."""
    identity = value.strip().lower() if kind == "email" else value
    digest = sha256(f"{kind}:{identity}".encode()).hexdigest()[:32]
    return f"host-{digest}" if kind == "host" else f"id-{digest}"


_SUBSCRIPTION_WINDOWS = {
    "codex": ({"default"}, {"primary", "secondary"}),
    "claude": ({"default"}, {"session", "weekly"}),
    "antigravity": ({"gemini", "claude_gpt"}, {"session", "weekly"}),
}


class SubscriptionAccount(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    account: SubscriptionAccountID
    provider: SubscriptionProvider


class SubscriptionWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    group: Literal["default", "gemini", "claude_gpt"] = "default"
    name: Literal["primary", "secondary", "session", "weekly"]
    remaining_percent: Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
    duration_minutes: Annotated[int | None, Field(ge=1)] = None
    resets_at: AwareDatetime | None = None


class SubscriptionBalance(SubscriptionAccount):
    node: Annotated[str, Field(min_length=1, max_length=80)]
    observed_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    windows: Annotated[tuple[SubscriptionWindow, ...], Field(max_length=4)] = ()

    def is_fresh_at(self, now: datetime) -> bool:
        return (
            bool(self.windows)
            and self.observed_at is not None
            and self.observed_at <= now
            and self.expires_at is not None
            and now < self.expires_at
            and all(window.resets_at is None or now < window.resets_at for window in self.windows)
        )

    def is_recent_at(self, now: datetime) -> bool:
        return (
            self.observed_at is not None
            and now - self.observed_at < SUBSCRIPTION_PROBE_REFRESH_AGE
            and self.is_fresh_at(now)
        )

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.observed_at is None or self.expires_at is None:
            if self.windows or self.observed_at is not None or self.expires_at is not None:
                raise ValueError("Subscription reading is missing its observation evidence")
        elif not self.windows or self.expires_at <= self.observed_at:
            raise ValueError("Subscription reading requires windows and a future expiry")
        slots = {(window.group, window.name) for window in self.windows}
        if len(slots) != len(self.windows):
            raise ValueError("Subscription reading repeats a quota window")
        groups, names = _SUBSCRIPTION_WINDOWS[self.provider]
        if any(group not in groups or name not in names for group, name in slots):
            raise ValueError("Subscription window does not belong to the provider")
        return self


class LiveSubscriptionBalances(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    observed_at: AwareDatetime
    entries: Annotated[tuple[SubscriptionBalance, ...], Field(max_length=128)]
    unavailable_hosts: UnavailableHosts

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if len({(entry.provider, entry.account) for entry in self.entries}) != len(self.entries):
            raise ValueError("Subscription balances repeat an account")
        if any(
            entry.observed_at is not None and entry.observed_at > self.observed_at
            for entry in self.entries
        ):
            raise ValueError("Subscription balance observation is in the future")
        return self


type NodeObservationState = LiveHostState
type NodeServiceState = Literal["responding", "degraded", "unavailable", "unverified"]
type NodeServiceKind = Literal["entry_gateway", "local_agent_host", "agent_host_peer"]


class NodeStatusService(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    service: NodeServiceKind
    state: NodeServiceState
    observed_at: AwareDatetime | None


class NodeStatusObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    state: NodeObservationState
    observed_at: AwareDatetime | None
    services: tuple[NodeStatusService, ...]
    agent_count: None = None
    up_since_at: None = None


class NodeStatusSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    scope: Literal["live_node_hosts"] = "live_node_hosts"
    observed_at: AwareDatetime
    nodes: tuple[NodeStatusObservation, ...]
    unavailable_hosts: UnavailableHosts
    full_cluster_status: Literal["unavailable"] = "unavailable"


class _ComputerWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ComputerTargetRow(_ComputerWire):
    """One row of `meiva computer list --json`."""

    target: str
    os: str
    status: str
    held_by: str | None
    notes: str
    browser_status: str = "unknown"


class ComputerDaemonStatus(_ComputerWire):
    """The computer-mcp daemon's `status` method result."""

    local_available: bool
    holder: Annotated[UUID, Field(strict=False)] | None
    holders: dict[str, Annotated[UUID, Field(strict=False)] | None]


class RemoteBridgeHealth(_ComputerWire):
    """The Windows remote desktop helper's `/healthz` body."""

    ok: bool
    session: dict[str, object]
    session_aborted: bool
    overlay_visible: bool
    lease_holder: str | None
