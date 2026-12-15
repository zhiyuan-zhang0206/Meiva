from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import ChatViewAction, ChatViewState, LiveSubagent
from base.api_contracts.runtime_event import ConfirmedSeq
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    authenticate_peer,
    canonical_json,
    check_signature,
)
from base.cluster.authority.peer_contract.wire import decode_peer_request
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AgentMessagePacket,
    AgentMessageScope,
    signed_message_packet,
)

OPERATOR_CALL = "operator.call"
OPERATOR_REPLY = "operator.reply"
OPERATOR_PEER_PATH = "/owner-local/operator-peer"
MAX_OPERATOR_REQUEST = 64 << 10
MAX_OPERATOR_REPLY = 8 << 20
_MAX_REQUEST_AGE = timedelta(seconds=30)
_MAX_FUTURE_SKEW = timedelta(seconds=5)

type OperatorPermission = (
    Literal["timeline", "send", "cancel", "workspace_document", "workspace_files", "attachment"]
    | ChatViewAction
)
type OperatorAction = (
    OperatorPermission
    | Literal["questions", "answer_questions", "steps", "activity", "displays_read"]
)
type OperatorQuery = OperatorAction | Literal["capabilities"]


def operator_permission(action: OperatorQuery) -> OperatorPermission:
    match action:
        case "capabilities" | "questions" | "steps" | "activity":
            return "timeline"
        case "answer_questions" | "displays_read":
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
    action: OperatorQuery
    membership_version: Generation
    membership_digest: Digest
    nonce: Digest
    issued_at: AwareDatetime
    head: Digest
    values: dict[str, JsonValue]


class OperatorReply(_Wire):
    attempt: Digest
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
    mark_displays_read: Literal[True] | None = Field(default=None, exclude_if=_unset)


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
    unread_count: int | None = Field(default=None, ge=0, exclude_if=_unset)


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


class _Packet(_Wire):
    envelope: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
    body: str


def encode_operator_packet(packet: AgentMessagePacket) -> bytes:
    if packet.placement:
        raise PeerContractError("operator relay does not carry replacement placement")
    return _Packet(
        envelope=packet.envelope.signing_bytes().decode(),
        signature=packet.envelope.signature.hex(),
        body=packet.body.decode(),
    ).wire()


def decode_operator_packet(raw: bytes) -> AgentMessagePacket:
    packet = _Packet.model_validate_json(raw)
    if packet.wire() != raw:
        raise PeerContractError("operator relay packet is not canonical")
    return AgentMessagePacket(
        decode_peer_request(packet.envelope.encode(), bytes.fromhex(packet.signature)),
        packet.body.encode(),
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


@dataclass(frozen=True, slots=True)
class OperatorAttempt:
    grant: OperatorPeerGrant
    packet: AgentMessagePacket

    def answer(self, trust: ClusterTrust, reply: AgentMessagePacket) -> OperatorReply:
        grant = self.grant
        peer = authenticate_peer(
            trust,
            reply.envelope,
            audience_node=grant.ingress,
            action=OPERATOR_REPLY,
            body=reply.body,
        )
        result = OperatorReply.model_validate_json(peer.body)
        call = OperatorCall.model_validate_json(self.packet.body)
        if (
            reply.placement
            or (peer.node_id, peer.agent, peer.generation)
            != (grant.audience, grant.agent, grant.generation)
            or (peer.membership.version, peer.membership.digest)
            != (call.membership_version, call.membership_digest)
            or result.attempt != self.packet.attempt_digest
            or result.wire() != peer.body
        ):
            raise PeerContractError("operator relay reply does not match the attempted delivery")
        return result


def permits_operator_payload(
    grant: OperatorPeerGrant, action: OperatorAction, values: dict[str, JsonValue]
) -> bool:
    if action == "workspace_files" and (source := values.get("source_item_id")) is not None:
        if isinstance(source, str) and source.startswith("owner-doc:"):
            return "workspace_document" in grant.actions
        return "timeline" in grant.actions
    return (
        action not in {"send", "attachment"}
        or values.get("quote") is None
        or "timeline" in grant.actions
    )


def operator_attempt(
    grant: OperatorPeerGrant,
    target: PlacementPrefix,
    trust: ClusterTrust,
    action: OperatorQuery,
    values: dict[str, JsonValue],
    nonce: str,
    now: datetime,
    sign: Callable[[bytes], bytes],
) -> OperatorAttempt:
    require_operator_scope(grant, target, action)
    if action != "capabilities" and not permits_operator_payload(grant, action, values):
        raise PeerContractError("This operator request requires the timeline scope")
    call = OperatorCall(
        action=action,
        membership_version=trust.revision.version,
        membership_digest=trust.revision.digest,
        nonce=nonce,
        issued_at=now,
        head=target.digests[-1],
        values=values,
    )
    packet = signed_message_packet(
        sign,
        AgentMessageScope(
            grant.cluster, grant.ingress, grant.audience, grant.agent, grant.generation
        ),
        action=OPERATOR_CALL,
        body=call.wire(),
    )
    return OperatorAttempt(grant, packet)


def accept_operator_call(
    trust: ClusterTrust,
    grant: OperatorPeerGrant,
    target: PlacementPrefix,
    packet: AgentMessagePacket,
    *,
    node: str,
    now: datetime,
) -> OperatorCall:
    peer = authenticate_peer(
        trust, packet.envelope, audience_node=node, action=OPERATOR_CALL, body=packet.body
    )
    call = OperatorCall.model_validate_json(peer.body)
    require_operator_scope(grant, target, call.action)
    if call.action != "capabilities" and not permits_operator_payload(
        grant, call.action, call.values
    ):
        raise PeerContractError("This operator request requires the timeline scope")
    if (
        packet.placement
        or (peer.node_id, peer.audience_node, peer.agent, peer.generation)
        != (grant.ingress, grant.audience, grant.agent, grant.generation)
        or (peer.membership.version, peer.membership.digest)
        != (call.membership_version, call.membership_digest)
        or call.head != target.digests[-1]
        or not -_MAX_FUTURE_SKEW <= now - call.issued_at <= _MAX_REQUEST_AGE
        or call.wire() != peer.body
    ):
        raise PeerContractError("operator relay request does not match its granted placement")
    return call
