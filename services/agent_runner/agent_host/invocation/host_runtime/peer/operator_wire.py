from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.live_chat import (
    ActiveSchedule,
    ChatViewAction,
    LiveHostModel,
    LiveOperations,
    LiveOperatorAgent,
    LiveShell,
    LiveSubagent,
    WorkerObservation,
)
from base.api_contracts.live_chat import (
    LiveGeneration as Generation,
)
from base.api_contracts.live_chat import (
    LiveNodeID as NodeID,
)
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    canonical_json,
    check_signature,
)

OPERATOR_PEER_PATH = "/host-local/operator-peer"
MAX_OPERATOR_REQUEST = 64 << 10
MAX_OPERATOR_REPLY = 8 << 20

type OperatorPermission = (
    Literal["timeline", "send", "cancel", "workspace_document", "workspace_files", "attachment"]
    | ChatViewAction
)
type OperatorAction = (
    OperatorPermission | Literal["questions", "answer_questions", "steps", "activity", "commands"]
)
type OperatorQuery = OperatorAction | Literal["capabilities"]


def operator_permission(action: OperatorQuery) -> OperatorPermission:
    match action:
        case "capabilities" | "questions" | "steps" | "activity" | "commands":
            return "timeline"
        case "answer_questions":
            return "send"
        case _:
            return action


__all__ = [
    "MAX_OPERATOR_REPLY",
    "MAX_OPERATOR_REQUEST",
    "OPERATOR_PEER_PATH",
    "ActiveSchedule",
    "Digest",
    "Generation",
    "LiveHostModel",
    "LiveOperations",
    "LiveOperatorAgent",
    "LiveShell",
    "LiveSubagent",
    "NodeID",
    "OperatorAction",
    "OperatorCall",
    "OperatorPeerGrant",
    "OperatorPermission",
    "OperatorQuery",
    "OperatorReply",
    "ReplyStatus",
    "ScopedOperatorCall",
    "WorkerObservation",
    "live_operations",
    "operator_permission",
    "permits_operator_payload",
    "require_operator_scope",
    "verify_operator_grant",
]

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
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


class ScopedOperatorCall(_Wire):
    action: OperatorAction
    agent: UUID7
    generation: Generation
    values: dict[str, JsonValue]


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
        activity=True if "timeline" in grant.actions else None,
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
        target.host_node,
        target.generation,
    ) != (grant.cluster, grant.agent, grant.audience, grant.generation):
        raise PeerContractError("operator relay requires the granted current Agent placement")


def permits_operator_payload(
    grant: OperatorPeerGrant, action: OperatorAction, values: dict[str, JsonValue]
) -> bool:
    if action == "workspace_files" and (source := values.get("source_item_id")) is not None:
        if isinstance(source, str) and source.startswith("host-doc:"):
            return "workspace_document" in grant.actions
        return "timeline" in grant.actions
    return (
        action not in {"send", "attachment"}
        or values.get("quote") is None
        or "timeline" in grant.actions
    )
