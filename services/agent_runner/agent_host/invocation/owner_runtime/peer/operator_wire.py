from typing import Annotated, Literal

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import ChatViewAction, ChatViewState, LiveSubagent
from base.api_contracts.runtime_event import ConfirmedSeq
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
    check_signature,
)

OPERATOR_PEER_PATH = "/owner-local/operator-peer"
MAX_OPERATOR_REQUEST = 64 << 10
MAX_OPERATOR_REPLY = 8 << 20

type OperatorPermission = (
    Literal["timeline", "send", "cancel", "workspace_document", "workspace_files", "attachment"]
    | ChatViewAction
)
type OperatorAction = (
    OperatorPermission | Literal["questions", "answer_questions", "steps", "activity"]
)
type OperatorQuery = OperatorAction | Literal["capabilities"]


def operator_permission(action: OperatorQuery) -> OperatorPermission:
    match action:
        case "capabilities" | "questions" | "steps" | "activity":
            return "timeline"
        case "answer_questions":
            return "send"
        case _:
            return action


type NodeID = Annotated[str, Field(min_length=1, max_length=128)]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Generation = Annotated[int, Field(ge=0, le=2**63 - 1)]
type ReplyStatus = Literal[200, 400, 404, 409, 503]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class OperatorPeerGrant(_Wire):
    domain: Literal["meiva.operator-peer-grant.v1"]
    cluster: NodeID
    ingress: NodeID
    audience: NodeID
    agent: UUID7
    generation: Generation
    actions: Annotated[tuple[OperatorPermission, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_scope(self) -> "OperatorPeerGrant":
        if len(set(self.actions)) != len(self.actions):
            raise ValueError("operator relay grant requires unique actions")
        return self


def verify_operator_grant(
    trust: ClusterTrust, payload: bytes, signature: bytes
) -> OperatorPeerGrant:
    check_signature(trust.verify, trust.operator_key, payload, signature)
    grant = OperatorPeerGrant.model_validate_json(payload)
    if payload != grant.wire() or grant.cluster != trust.cluster_id:
        raise PeerContractError("operator relay grant is outside the committed cluster")
    _ = trust.require_active(grant.ingress)
    _ = trust.require_active(grant.audience)
    return grant


class OperatorCall(_Wire):
    ingress: NodeID
    agent: UUID7
    generation: Generation
    action: OperatorQuery
    values: dict[str, JsonValue]


class OperatorReply(_Wire):
    status: ReplyStatus
    values: dict[str, JsonValue]


def _unset(value: object) -> bool:
    return value is None


def _zero(value: int) -> bool:
    return value == 0


class LiveOperations(_Wire):
    submit: bool
    stop: bool
    set_chat_visibility: Literal[True] | None = Field(default=None, exclude_if=_unset)
    advance_chat_seen: Literal[True] | None = Field(default=None, exclude_if=_unset)
    mark_chat_unread: Literal[True] | None = Field(default=None, exclude_if=_unset)
    clear_chat_unread: Literal[True] | None = Field(default=None, exclude_if=_unset)
    attachments: Literal[True] | None = Field(default=None, exclude_if=_unset)
    workspace_files: Literal[True] | None = Field(default=None, exclude_if=_unset)


class ScopedOperatorCall(_Wire):
    action: OperatorAction
    agent: UUID7
    generation: Generation
    values: dict[str, JsonValue]


class ActiveSchedule(_Wire):
    id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None
    external_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None
    source: Literal["platform", "harness"]
    name: Annotated[str, Field(min_length=1, max_length=1024)]
    status: Literal["scheduled", "running", "stopped", "error"]
    trigger_kind: Literal["at", "cron", "every"]
    cron_expr: Annotated[str, Field(max_length=1024)] | None
    interval_seconds: Annotated[int, Field(gt=0)] | None
    run_at: AwareDatetime | None
    timezone: Annotated[str, Field(max_length=128)] | None
    next_launch_at: AwareDatetime | None

    @model_validator(mode="after")
    def validate_identity(self) -> "ActiveSchedule":
        if (self.source == "platform", self.source == "harness") != (
            self.id is not None,
            self.external_id is not None,
        ):
            raise ValueError("active schedule identity differs from its source")
        return self


type _DisplayText = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class LiveOwnerModel(_Wire):
    model: _DisplayText
    reasoning_effort: _DisplayText | None


class WorkerObservation(_Wire):
    parent: UUID7
    worker: LiveSubagent


class LiveOperatorAgent(_Wire):
    agent: UUID7
    generation: Generation
    harness: Harness
    node: NodeID
    capabilities: LiveOperations
    alias: ConfirmedSeq | None = None
    status: Literal["running", "idling"] | None = Field(default=None, exclude_if=_unset)
    chat_view: ChatViewState | None = Field(default=None, exclude_if=_unset)
    active_schedules: tuple[ActiveSchedule, ...] | None = Field(default=None, exclude_if=_unset)
    owner_model: LiveOwnerModel | None = Field(default=None, exclude_if=_unset)
    subagents: tuple[LiveSubagent, ...] | None = Field(default=None, exclude_if=_unset)
    worker_observations: tuple[WorkerObservation, ...] | None = Field(
        default=None, exclude_if=_unset
    )
    harness_workers_count: int = Field(default=0, ge=0, exclude_if=_zero)
    active_shells_count: int = Field(default=0, ge=0, exclude_if=_zero)
    worker_parent: UUID7 | None = Field(default=None, exclude_if=_unset)
    worker: LiveSubagent | None = Field(default=None, exclude_if=_unset)
    kind: Literal["cluster", "external"] | None = Field(default=None, exclude_if=_unset)
    client_name: str | None = Field(default=None, exclude_if=_unset)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_unset)


def live_operations(grant: OperatorPeerGrant) -> LiveOperations:
    return LiveOperations(
        submit="send" in grant.actions,
        stop="cancel" in grant.actions,
        set_chat_visibility=True if "set_chat_visibility" in grant.actions else None,
        advance_chat_seen=True if "advance_chat_seen" in grant.actions else None,
        mark_chat_unread=True if "mark_chat_unread" in grant.actions else None,
        clear_chat_unread=True if "clear_chat_unread" in grant.actions else None,
        workspace_files=True if "workspace_files" in grant.actions else None,
        attachments=True if {"attachment", "send"} <= set(grant.actions) else None,
    )


def require_operator_scope(
    grant: OperatorPeerGrant,
    target: PlacementPrefix,
    action: OperatorQuery,
) -> None:
    required = operator_permission(action)
    if action == "attachment" and "send" not in grant.actions:
        raise PeerContractError("Attachment operations require the granted send action")
    if required not in grant.actions or (
        target.cluster_id,
        target.agent,
        target.owner_node,
        target.generation,
    ) != (grant.cluster, grant.agent, grant.audience, grant.generation):
        raise PeerContractError("operator relay requires the granted current Agent placement")


def permits_operator_payload(
    grant: OperatorPeerGrant, action: OperatorAction, values: dict[str, JsonValue]
) -> bool:
    if action == "workspace_files" and (source := values.get("source_item_id")) is not None:
        if isinstance(source, str) and source.startswith(("owner-doc:", "host-doc:")):
            return "workspace_document" in grant.actions
        return "timeline" in grant.actions
    return (
        action not in {"send", "attachment"}
        or values.get("quote") is None
        or "timeline" in grant.actions
    )
