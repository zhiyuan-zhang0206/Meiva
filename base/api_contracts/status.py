"""Machine-status API contract — the roster row the gateway serves and the CLI
renders.

Downshifted from `gateway/cluster/schemas.py` so both sides of the wire can name
one type: the gateway registers it on `/api/cluster/roster` + the status panel
(so it keeps its OpenAPI schema name `MachineStatus`), and `cli` thin clients
(`meiva cluster status`) validate the response against it without importing up
into `gateway`. Gateway-only status models (ClusterPanel, SystemStatus,
ServiceItem, ...) stay in `gateway.cluster.schemas`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from base.api_contracts.web.statistics import StatsTokens
from base.host.resource.reading import ResourceSample

# meiva:note
# Why a host's status snapshot reads `paused` — the first true clause of the
# paused verdict, in the verdict's own order (ops/cluster_status/__init__.py::_paused_reason):
#   no_state — the database snapshot read failed
#   startup  — the serving gate has not reached `serving` (a start is in flight, a stop
#              has begun, or a failed start parked it)
PausedReason = Literal["no_state", "startup"]


SchemaMismatchKind = Literal[
    "schema-ahead-of-code",
    "schema-behind-code",
    "divergent",
    "invalid-migration-layout",
    "unavailable",
]


class SchemaMismatchStatus(BaseModel):
    """A current schema mismatch, invalid layout, or unavailable comparison."""

    model_config = ConfigDict(frozen=True)

    kind: SchemaMismatchKind
    machine: str
    detail: str


class AgentMachineRow(BaseModel):
    """One machine as exposed to agents via meiva.agents.list_machines().

    Intentionally minimal: name + free-text description + determinate liveness.
    A paused host is still live, but a reached host whose status operation
    failed has no liveness verdict, so `live=False` until a probe returns a
    concrete paused value. role / gateway_url stay internal to ops and are not
    surfaced to agents.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    description: str | None = None
    live: bool
    is_staging: bool = False


class MachineStatus(BaseModel):
    """A machines-table row state — augmented with live probe results.

    `online` / `paused` come from each machine's ops `status_probe`: the last one
    the heartbeat liveness pass made (the default read, see `observed_at`), or a
    dial within the configured roster deadline (a fresh read):
    - online=True + paused has a value: probe succeeded
    - online=False + paused=None: probe failed (network unreachable /
      gateway down)
    - online=True + paused=None: ops server responded, but the operation failed
      or its response did not match ClusterStatus (abnormal)
    """

    model_config = ConfigDict(frozen=True)

    name: str
    # Three orthogonal capability flags — any combination can be true on a
    # single host. The roster groups machines by capability rather than
    # carrying a single categorical "role", so a machine is never reasoned
    # about as "having multiple roles": it just answers independent yes/no
    # questions. serve_observability_station defaults False (added to the wire
    # in WP2) so a client talking to a pre-station gateway parses its rows —
    # the roster row's capability set is also derivable from the machines
    # table's role column server-side.
    serve_gateway: bool
    serve_agent_runner: bool
    serve_observability_station: bool = False
    gateway_url: str
    # When a process owning this machine last announced it was up (`meiva start`,
    # or the ops daemon at its own boot) — a boot/announce stamp, NOT a
    # heartbeat, which is why it is rendered "up since" and never freshness-tested.
    # Liveness is `online`, a live probe. Called `last_seen_at` until #981.
    up_since_at: datetime
    online: bool
    paused: bool | None  # None = unknown (probe failed)
    # meiva:note
    # Which clause of the host's paused verdict fired, when known (no_state /
    # startup — see ops/cluster_status/__init__.py::_paused_reason). None = not paused, or the row
    # carries no verdict to decompose (probe failed / abnormal-state row).
    paused_reason: PausedReason | None = None
    description: str | None = None  # free-text machine metadata; NULL when unset
    # Set when the host announced an intentional `meiva stop` (cleared on next
    # `meiva start`). Lets a consumer show offline+stopped_at as "stopped"
    # (deliberate) vs offline+null as "offline" (crash) — the live probe alone
    # cannot tell them apart.
    stopped_at: datetime | None = None
    # Operator-set staging flag (migration 20260812T000000): a staging host is
    # registered + roster-visible but excluded from the rollout target set
    # (`list_agent_runners` / the fan-out). Read-only on this wire — set via
    # `meiva cluster mark-staging` / `unmark-staging`.
    is_staging: bool = False
    # This node's prod-source HEAD commit (None when the probe failed / could not
    # read it). There is no cluster pin to compare it against.
    head_sha: str | None = None
    # The commit the process that answered this node's ClusterStatus probe froze
    # at its own boot (`base.native_process.loaded_commit`; None when the probe failed or the
    # process froze nothing). head_sha is the checkout; running_sha is the code
    # that process holds. They diverge when the checkout advanced but the process
    # was not restarted — only running_sha reveals the stale code.
    running_sha: str | None = None
    schema_mismatch: SchemaMismatchStatus | None = None
    # The probe responder self-reported a machine_name that did NOT match the row
    # this probe targeted — a structural red flag that a loopback/misregistered
    # gateway_url made the gateway dial the wrong host (or itself) and answer under
    # the wrong identity. A loud third state, neither online nor a plain offline:
    # when True, `online` is False and the roster marks the row "identity-mismatch".
    identity_mismatch: bool = False
    # When the status shown here was probed. Set when the row renders the heartbeat
    # liveness pass's snapshot (the default read: its age is at most a few
    # minutes), None on a fresh read, which dials the host now.
    observed_at: datetime | None = None
    # Per-host runtime, mirrored from this node's ClusterStatus probe. shell_count
    # is the live agent shell-session count; agent-host/watchdog are pidfile
    # liveness. All default to the "unknown" value used when a probe times out.
    shell_count: int = 0
    agent_host_online: bool | None = None
    supervisor_online: bool | None = None
    agent_count: int = 0
    session_count: int = 0
    # Sessions grouped by agent for hierarchical display.
    agent_groups: list[dict[str, object]] = []
    # meiva:note
    # This machine's LIVE CPU / memory / disk reading (base.host.resource.sample) — one sample, not
    # a series: the history lives in Prometheus (issue #46) and this is the degraded answer for a
    # deployment without the LGTM backend. None when psutil could not read the machine.
    resource: ResourceSample | None = None


type LiveHostState = Literal["responding", "unavailable", "unverified"]


class LiveHostPeerObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    state: LiveHostState


class LiveHostStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    observed_at: AwareDatetime
    peers: tuple[LiveHostPeerObservation, ...]

    @model_validator(mode="after")
    def validate_nodes(self) -> Self:
        names = {peer.node for peer in self.peers}
        if not self.node or self.node in names or "" in names or len(names) != len(self.peers):
            raise ValueError("Host status requires unique enrolled Nodes")
        return self


type HostUsageWindow = Literal[0, 1, 6, 24, 72, 168, 720]


class HostUsageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hours: HostUsageWindow


class HostTurnStatus(StrEnum):
    """Where a host turn's journal row (`host_turns.status`) stands."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class HostTurnFailure(StrEnum):
    """Why a turn did not complete (`host_turns.failure_reason`); the journal CHECKs this set."""

    NOT_SUBMITTED = "not_submitted"
    INTERRUPTED = "interrupted"
    EXECUTION_UNCERTAIN = "execution_uncertain"
    DAEMON_RESTART = "daemon_restart"


class HostTurnFailureCause(StrEnum):
    """What the host saw end a turn that did not complete, kept beside the turn when it settles.

    `auth` and `quota` are a provider error a harness adapter recognised from the provider's own
    structured error (its HTTP status or error code), never from reply text. `host_stop` is the
    host stopping the turn: a shutdown cancelled it, or a restart found it still running.
    """

    AUTH = "auth"
    QUOTA = "quota"
    HOST_STOP = "host_stop"


class HostTurnFailureClass(StrEnum):
    """The class of a turn that did not complete, derived at read time (`turn_failure_class`)."""

    AUTH = "auth"
    QUOTA = "quota"
    HOST_STOP = "host_stop"
    INTERRUPTED = "interrupted"
    UNCERTAIN = "uncertain"
    NOT_SUBMITTED = "not_submitted"
    # An interrupted turn with no recorded cause: the provider ended without a result (a crash,
    # a transport failure, an outcome the host could not read), an operator settled a parked turn,
    # or the turn settled before causes were recorded.
    UNATTRIBUTED = "unattributed"


# meiva:note
# One derivation for every reader (the outcome SLIs, the health endpoint): the class is never
# stored, only the facts it comes from. A recognised provider error wins, because it says why the
# provider stopped; then the journal's own reason; an interrupted turn is an operator's or agent's
# interrupt when a cancel was requested for it (for a steered input, for its foreground), a host
# stop when the host recorded one, and unattributed otherwise. A stored value outside its
# vocabulary, or a combination the journal cannot hold, raises.
def turn_failure_class(
    status: str, reason: str | None, cause: str | None, *, cancel_requested: bool
) -> HostTurnFailureClass:
    """The failure class of a settled turn that did not complete, from its stored facts."""
    settled = HostTurnStatus(status)
    failure = None if reason is None else HostTurnFailure(reason)
    recorded = None if cause is None else HostTurnFailureCause(cause)
    if settled in (HostTurnStatus.RUNNING, HostTurnStatus.COMPLETED) or failure is None:
        raise ValueError(f"a {settled} turn has no failure class")
    if recorded is HostTurnFailureCause.AUTH:
        return HostTurnFailureClass.AUTH
    if recorded is HostTurnFailureCause.QUOTA:
        return HostTurnFailureClass.QUOTA
    match settled, failure:
        case HostTurnStatus.FAILED, HostTurnFailure.NOT_SUBMITTED if recorded is None:
            return HostTurnFailureClass.NOT_SUBMITTED
        case HostTurnStatus.FAILED, HostTurnFailure.INTERRUPTED if cancel_requested:
            return HostTurnFailureClass.INTERRUPTED
        case HostTurnStatus.FAILED, HostTurnFailure.INTERRUPTED if recorded is not None:
            return HostTurnFailureClass.HOST_STOP
        case HostTurnStatus.FAILED, HostTurnFailure.INTERRUPTED:
            return HostTurnFailureClass.UNATTRIBUTED
        case HostTurnStatus.RECONCILIATION_REQUIRED, HostTurnFailure.EXECUTION_UNCERTAIN if (
            recorded is None
        ):
            return HostTurnFailureClass.UNCERTAIN
        case HostTurnStatus.RECONCILIATION_REQUIRED, HostTurnFailure.DAEMON_RESTART if (
            recorded is None
        ):
            return HostTurnFailureClass.HOST_STOP
        case _:
            raise ValueError(f"a {settled} turn cannot fail as {failure} with cause {recorded}")


class HostTurnActivity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agents: int
    started: int
    completed: int
    failed: int
    reconciliation_required: int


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
    unavailable_nodes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if len({(entry.provider, entry.account) for entry in self.entries}) != len(self.entries):
            raise ValueError("Subscription balances repeat an account")
        if any(
            entry.observed_at is not None and entry.observed_at > self.observed_at
            for entry in self.entries
        ):
            raise ValueError("Subscription balance observation is in the future")
        if len(set(self.unavailable_nodes)) != len(self.unavailable_nodes):
            raise ValueError("Subscription balances repeat an unavailable node")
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
    full_cluster_status: Literal["unavailable"] = "unavailable"
