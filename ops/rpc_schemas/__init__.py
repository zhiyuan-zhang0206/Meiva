"""Typed RPC envelopes and supported lifecycle/agent result models."""

from datetime import datetime
from enum import StrEnum
from typing import Literal, TypeGuard, get_args
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    field_validator,
    model_serializer,
    model_validator,
)

from base.agents.messages.envelope import validate_source
from base.agents.observation.evidence import AvailabilityReason
from base.api_contracts.agent_contract import (
    Harness,
    InterruptResult,
    RestartResult,
)
from base.api_contracts.caller_identity import CallerIdentity, is_caller_source
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

# Re-exported so existing `ops.rpc_schemas` importers keep their import paths.
from ops.rpc_schemas.content import UserContent

# Re-exported so existing `ops.rpc_schemas` importers keep their import paths.
from ops.rpc_schemas.harness_timeline import (
    HarnessTimelineReadRequest as HarnessTimelineReadRequest,
)
from ops.rpc_schemas.harness_timeline import HarnessTimelineWindow as HarnessTimelineWindow
from ops.rpc_schemas.harness_timeline import RecordBodyBatchResult as RecordBodyBatchResult
from ops.rpc_schemas.harness_timeline import RecordQuoteEvidence as RecordQuoteEvidence
from ops.rpc_schemas.harness_timeline import RecordUnreadable as RecordUnreadable
from ops.rpc_schemas.messages import AgentMessageIn as AgentMessageIn
from ops.rpc_schemas.op_envelope import OpEnvelope as OpEnvelope
from ops.rpc_schemas.transfer import TransferAgentRequest as TransferAgentRequest
from ops.rpc_schemas.transfer import TransferAgentResponse as TransferAgentResponse
from ops.rpc_schemas.transfer import WorkspaceBundleManifest as WorkspaceBundleManifest
from ops.rpc_schemas.transfer import WorkspaceExportRequest as WorkspaceExportRequest
from ops.rpc_schemas.transfer import WorkspaceManifestEntry as WorkspaceManifestEntry
from ops.rpc_schemas.transfer import (
    WorkspaceTransferAbortPayload as WorkspaceTransferAbortPayload,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferAbortResult as WorkspaceTransferAbortResult,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferFinalizePayload as WorkspaceTransferFinalizePayload,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferFinalizeResult as WorkspaceTransferFinalizeResult,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferImportPayload as WorkspaceTransferImportPayload,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferImportResult as WorkspaceTransferImportResult,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferPreparePayload as WorkspaceTransferPreparePayload,
)
from ops.rpc_schemas.transfer import (
    WorkspaceTransferPrepareResult as WorkspaceTransferPrepareResult,
)


def _canonical_model_overlay(config: dict[str, object] | None) -> dict[str, object] | None:
    from base.agents.model.model_id import normalize_model_id

    model = config.get("llm_model") if config is not None else None
    if config is None or not isinstance(model, str):
        return config
    return {**config, "llm_model": normalize_model_id(model)}


class SpawnAgentRequest(BaseModel):
    """POST /api/keyed/v1/agents request body — for frontend / SDK; frontend does
    not need to know checkpoint ids.

    If `fork_from` is given, the gateway resolves the source internally.
    Native forks pin a checkpoint and External forks pin a provider session
    on the source runner after schema expansion.

    Fork config rule: a fork keeps the source's effective config so the
    inherited context stays cache-valid. The only allowed config change is
    ADDING skills to `skills_to_inject_into_system_prompt` /
    `skills_to_expand_at_start` (supersets); anything else is rejected with
    `fork_config_change_not_allowed`. A fork WITHOUT config inherits the
    source's resolved overlay + preset verbatim.

    `spawner` default "user" — frontend spawn button does not need to
    pass it; external callers (claude-code / SDK paths `agent:N` etc.)
    pass their own identifier so the frontend sidebar groups them under
    a separate root section by spawner.

    `prompt_source` is **required only when prompt is given** —
    INSERTed into inbound_messages.source; the envelope wrap marks who
    the message came from. Frontend passes "user"; SDK paths pass
    f"agent:{my_id}". This differs from spawner: spawner is "who
    created the agent", source is "from whom the prompt arrived".

    The schema does not give prompt_source a default — to avoid the
    "caller forgot to pass it and got silently tagged user,
    contaminating envelope source" anti-pattern (one of the
    `or default` forms AGENTS.md prohibits); both kinds of callers must
    explicitly identify themselves.
    """

    model_config = ConfigDict(extra="forbid")

    prompt: UserContent | None = None
    spawner: str = Field(default="user", min_length=1, max_length=64)
    display_to_user: StrictBool | None = Field(
        default=None,
        description="Defaults to visible for human credentials and hidden for machine credentials.",
    )
    fork_from: int | None = Field(default=None, gt=0)
    prompt_source: str | None = Field(default=None, min_length=1, max_length=64)
    # Target physical host (multi-machine placement); None = local. The gateway creates the row (create_agent_row) and forwards a launch op.
    machine: str | None = Field(default=None, min_length=1, max_length=64)
    config: dict[str, object] | None = Field(default=None)
    # Optional initial label (spawner-assigned role). Stored sticky so the
    # labeler does not overwrite it; the agent can change it via meiva.self.set_label.
    label: str | None = Field(default=None, max_length=64)
    # meiva:note
    # `config` may name the runtime loop the agent is born on as `config["harness"]`, beside the
    # config fields (`split_overlay_columns` in `base.agents.model.overlay_columns`).
    # Validation takes it out: `config` then holds config fields only and `harness` returns the
    # parsed value, so nothing downstream sees a config key that is really a column of the agent's
    # row. Serialization puts it back, so a dump of the request round-trips and the creation
    # identity covers it. A fork inherits its source's harness; naming a different one fails the
    # birth instead of overriding it, and an unknown value is a 422 here rather than a fallback
    # to the default.
    # meiva:link base/agents/docs/harness/harness.md
    _harness: Harness | None = PrivateAttr(default=None)

    @property
    def harness(self) -> Harness | None:
        return self._harness

    @field_validator("config")
    @classmethod
    def _canonical_config_model(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        return _canonical_model_overlay(value)

    @model_validator(mode="after")
    def _split_harness(self) -> "SpawnAgentRequest":
        from base.agents.model.overlay_columns import split_overlay_columns
        from base.packages.plugins.plugin_errors import InvalidConfigOverlay

        if self.config is None or "harness" not in self.config:
            return self
        try:
            columns = split_overlay_columns(self.config)
        except InvalidConfigOverlay as exc:
            raise ValueError(str(exc)) from exc
        self._harness = columns.harness
        self.config = columns.fields or None
        return self

    @model_serializer(mode="wrap")
    def _serialize_with_harness(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        raw = object_of(handler, self)
        if not is_object_dict(raw):
            raise TypeError(f"SpawnAgentRequest serialized to {type(raw).__name__}, not an object")
        if self._harness is None:
            return raw
        config = raw.get("config")
        held = config if is_object_dict(config) else {}
        return {**raw, "config": {**held, "harness": self._harness.value}}

    @model_validator(mode="after")
    def _validate_prompt_source(self) -> "SpawnAgentRequest":
        if self.prompt is not None and self.prompt_source is None:
            raise ValueError("prompt_source required when prompt is given")
        # Reject an unrecognized source at the boundary (422) instead of
        # deferring to the agent claim node, where wrap_inbound raises
        # ValueError on the bad source and kills the just-spawned process.
        # Same legal set as the claim-side wrap — single-sourced via
        # base.agents.messages.envelope.validate_source.
        if self.prompt_source is not None:
            if self.prompt is None:
                raise ValueError("prompt required when prompt_source is given")
            validate_source(self.prompt_source)
        if self.fork_from is None:
            from base.agents.model.overlay_columns import require_spawn_model

            require_spawn_model(self.config)
        return self


class LaunchAgentRequest(BaseModel):
    """Wake a gateway-created agent using its committed launch attempt.

    The gateway commits the row and first prompt before dispatch. The runner
    validates placement and attempt identity; it never inserts another prompt.
    Config snapshots carry the per-agent settings used for admission.
    """

    model_config = ConfigDict(extra="forbid")

    agent_id: int
    launch_attempt_id: UUID
    config: dict[str, object] | None = None
    birth_config: dict[str, object] | None = None


class ConfigNormalization(BaseModel):
    """Spawn config_overlay settlement receipt (task #4306): the sent id and
    the registered fallback it was rewritten to; present only on a rewrite."""

    requested: str
    resolved: str


class SpawnedAgent(BaseModel):
    """Creation receipt; execution_observed never asserts a completed turn.

    Runner RPCs carry only `id`. The gateway adds the optional observation
    fields after the launch request is accepted, preserving older ID consumers.
    """

    id: int
    config_normalized: ConfigNormalization | None = None
    accepted: bool | None = None
    execution_observed: bool | None = None
    reason: AvailabilityReason | None = None
    observed_at: datetime | None = None


# meiva:note
# POST /api/agents/{id}/restart request body — fully optional.
#
# `source` default "user" — frontend restart button does not need to
# pass it; SDK paths pass f"agent:{my_id}". Written into the lifecycle
# 'restart' inbound's source; the claim-side dispatch composes it into
# the marker `[system ts] Restart was accepted from {source}` (an idle
# agent) or into the note that resumes its unfinished turn, so the agent
# knows who restarted it.
#
# `config_overlay`, when nonempty, is validated by the restart operation (which holds the home
# its plugin config classes come from) before it reaches either gateway or runner writes,
# merged into the persistent agent overlay, and carried in the restart inbound payload.
#
# `at_turn_end` is the agent's own restart (`meiva.self.restart` on an external harness, or one
# that changes harness): the request passes the same validation as any restart, then the home
# runner records it as a pending `restart` command (source `self`) instead of acting at once, and
# the host applies it when the running turn ends. It requires `source == "agent:<id>"` for the
# agent it targets, so one agent cannot queue another's restart as its own.
class RestartAgentRequest(BaseModel):
    source: str = Field(default="user", min_length=1, max_length=64)
    message: UserContent
    config_overlay: dict[str, object] | None = None
    at_turn_end: bool = False

    @field_validator("config_overlay")
    @classmethod
    def _canonical_overlay_model(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        return _canonical_model_overlay(value)

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str) -> str:
        # Lifecycle sources are opaque audit labels, except a declared external
        # agent, which must be well-formed.
        if is_caller_source(value):
            CallerIdentity.from_source(value)
        return value


class RestartAgentResponse(BaseModel):
    """POST /api/agents/{id}/restart response.

    `enqueued`: native restart is durable; the host completes claim and
        checkpoint settlement before admitting the next incarnation.
    """

    status: RestartResult


# meiva:note
# POST /api/agents/{id}/compact response: the durable `compact_request` inbound.
#
#     The request is queued, not applied; the agent summarizes at its next turn.
class CompactAgentResponse(BaseModel):
    inbound_id: int


# meiva:note
# POST /api/agents/{id}/interrupt response.
#
#     `interrupted`: the agent had a running turn and its interruption was requested. A native
#         turn has stopped; an external harness reports how its CLI stopped through the timeline.
#     `not_running`: no turn was running, so the message was delivered like any other chat.
class InterruptAgentResponse(BaseModel):
    status: InterruptResult


class ShellInfo(BaseModel):
    """One live persistent-shell session of an agent — a session named
    `…-agent-<id>-shell-<sid>[-<name>]`. `id` is the agent-local session id
    (the int the agent uses to drive it); `name` is the optional slug label
    (a watcher carries the conventional name "watcher"), None when unnamed.
    The agent's own process session has no `-shell-` segment and is excluded.

    `created_at` / `uptime_seconds` come from the runner's session record
    (the launch epoch, resolved to the cluster timezone); `expires_at` is
    the gateway-owned TTL deadline from `agent_shell_ttls` — None when the
    session has no TTL row (page and schedule sessions carry their own
    lifecycle)."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str | None = None
    created_at: datetime | None = None
    uptime_seconds: int = 0
    expires_at: datetime | None = None


class SessionInfo(BaseModel):
    """A single live session entry — name, creation time, uptime seconds."""

    model_config = ConfigDict(frozen=True)

    name: str
    created_at: datetime | None = None
    uptime_seconds: int = 0


# ─── ops cluster-RPC wire ────────────────────────────────────────────────────
# The gateway <-> agent-runner control-op contract. Both ends validate against
# these instead of hand-indexing dicts: the gateway routers that call
# `dispatch_to_machine` and the agent-runner ops server's `_dispatch`. The
# request envelope carries one OpKind + its payload; the response envelope
# carries the op outcome + the per-kind result (or an error payload on failure).

# The op vocabulary — the discriminator the daemon's `_dispatch` switches on;
# lives here (not cluster_rpc.py) beside its models; `ops.cluster.rpc` re-exports it.
OpKind = Literal[
    "spawn-launch",
    "launch-reconcile",
    "lifecycle",
    "status_probe",
    "config_read",
    "config_write",
    "config_audit_read",
    "inventory_read",
    "inventory_write",
    "shell_probe",
    "shell_counts",
    "shell_kill",
    "agent_skill_view",
    "shell_capture",
    "schedule_capture",
    "harness_probe",
    "upload-receive-v2",
    "to_user_read",
    "ongoing_read",
    "harness_timeline_read",
    "workspace_transfer_seal",
    "harness_fork_locator",
    "workspace_transfer_prepare",
    "workspace_transfer_import",
    "workspace_transfer_promote",
    "workspace_transfer_ready",
    "workspace_transfer_launch",
    "workspace_transfer_finalize",
    "workspace_transfer_abort",
]


def is_op_kind(kind: str) -> TypeGuard[OpKind]:
    """Admit the current wire vocabulary before lookup, dedupe or dispatch effects."""
    return kind in get_args(OpKind)


class OpStatus(StrEnum):
    """Completion of one machine RPC, independent of its per-kind business result."""

    COMPLETED = "completed"
    FAILED = "failed"


class OpResponse(BaseModel):
    """Machine RPC response with a per-kind result or an error payload."""

    status: OpStatus
    result: dict[str, object]


class ReleaseAgentRequest(BaseModel):
    hide: StrictBool = False
    message: UserContent | None = None
    source: str = Field(default="user", min_length=1, max_length=64)

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        validate_source(value)
        return value


class ReleaseAgentResponse(BaseModel):
    status: Literal["idling"]
    killed_shell_ids: list[int] = Field(default_factory=list)
    cancelled_schedule_ids: list[int] = Field(default_factory=list)
    visibility_supported: bool | None = None


# ── per-OpKind result models ──


class FieldWriteResult(BaseModel):
    """One field/item's write verdict: `ok`, plus a human `reason` when rejected.
    Shared by config field results and inventory plugin/MCP results. The gateway
    keeps its own frontend-facing ConfigFieldWriteResult / InventoryItemWriteResult
    (structurally identical) so the OpenAPI schema the frontend consumes is
    unchanged; this is the wire-side twin the ops functions build."""

    ok: bool
    reason: str | None = None


class HostConfigField(BaseModel):
    """One host-scope config field as `config_read` reports it — the effective
    value (sensitive ones masked upstream) plus its edit/capability flags."""

    value: object
    overridden: bool
    remote_writable: bool
    can_enable: bool | None = None
    reason: str | None = None


class ConfigAuditReadResult(BaseModel):
    """`config_audit_read` op result — this host's recent `.env`-write records,
    newest first (raw record shape; values were redacted at write time)."""

    machine: str
    records: list[dict[str, object]]


class ConfigReadResult(BaseModel):
    """`config_read` op result — this host's host-scope fields + its editable
    override set."""

    machine: str
    host_fields: dict[str, HostConfigField]
    raw_overrides: dict[str, object]


class ConfigWriteOpResult(BaseModel):
    """`config_write` op result — per-field verdicts + the atomic `applied` flag +
    the union of restart targets. The gateway maps this onto its frontend-facing
    ConfigWriteResult (dropping `machine`)."""

    machine: str
    results: dict[str, FieldWriteResult]
    applied: bool
    restart_required: list[str]


class HarnessModelOption(BaseModel):
    id: str
    reasoning_effort_options: list[str] = Field(default_factory=list)
    reasoning_effort_default: str | None = None


class AgentSessionGroup(BaseModel):
    """One agent's shell/watcher sessions, grouped for the status page. The
    agent process itself is native, so a group forms only for an agent with at
    least one shell; `label` is resolved later (empty at grouping time)."""

    agent_id: int
    label: str
    shells: list[SessionInfo]
