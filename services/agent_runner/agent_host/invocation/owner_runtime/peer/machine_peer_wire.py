from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, model_validator

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    machine_schedule_principal,
    request_digest,
)
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    authenticate_peer,
    body_digest,
    canonical_json,
    check_signature,
)
from base.daemon.schedules.occurrence import OccurrenceKey
from base.daemon.schedules.owner_definition import ScheduleWake
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AckBody,
    AgentMessagePacket,
    AgentMessageScope,
    signed_message_packet,
)

MACHINE_SUBMIT = "machine-schedule.submit"
MACHINE_LOOKUP = "machine-schedule.lookup"
MACHINE_ACK = "machine-schedule.ack"

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ScheduleNumber = Annotated[int, Field(gt=0, le=2**63 - 1)]
type Generation = Annotated[int, Field(ge=0, le=2**63 - 1)]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class MachineScheduleGrant(_Wire):
    domain: Literal["meiva.machine-schedule-grant.v1"] = "meiva.machine-schedule-grant.v1"
    cluster: str
    source: str
    schedule: ScheduleNumber
    script_digest: Digest
    target: UUID7
    audience: str
    generation: Generation

    @model_validator(mode="after")
    def require_remote(self) -> "MachineScheduleGrant":
        if not self.source or not self.audience or self.source == self.audience:
            raise ValueError("machine schedule peer grant requires distinct enrolled nodes")
        return self


class MachineScheduleSend(_Wire):
    grant: Digest
    nominal_fire_at: str
    caller_birth: Digest
    ordinal: ScheduleNumber
    wake: ScheduleWake

    def key(self) -> OperationKey:
        stable: dict[str, object] = {
            "domain": "meiva.machine-schedule-call.v1",
            "grant": self.grant,
            "slot": self.nominal_fire_at,
            "caller": self.caller_birth,
            "ordinal": self.ordinal,
        }
        return OperationKey(f"machine-schedule:{body_digest(canonical_json(stable))}")

    def inbound(self, grant: MachineScheduleGrant) -> InboundRequest:
        if (self.wake.agent, self.grant) != (grant.target, body_digest(grant.wire())):
            raise PeerContractError("machine schedule request differs from its operator grant")
        slot = OccurrenceKey.from_iso(str(grant.schedule), self.nominal_fire_at)
        if slot.nominal_fire_at_iso != self.nominal_fire_at:
            raise PeerContractError("machine schedule occurrence is not canonical")
        return InboundRequest(
            grant.target,
            grant.generation,
            machine_schedule_principal(grant.source),
            self.key(),
            "chat",
            self.wake.content,
        )


def verify_machine_schedule_grant(
    trust: ClusterTrust, payload: bytes, signature: bytes
) -> MachineScheduleGrant:
    check_signature(trust.verify, trust.operator_key, payload, signature)
    grant = MachineScheduleGrant.model_validate_json(payload)
    if grant.wire() != payload or grant.cluster != trust.cluster_id:
        raise PeerContractError("machine schedule grant belongs to another cluster or wire version")
    _ = trust.require_active(grant.source)
    _ = trust.require_active(grant.audience)
    return grant


def machine_schedule_packet(
    sign: Callable[[bytes], bytes],
    grant: MachineScheduleGrant,
    request: MachineScheduleSend,
    *,
    lookup: bool,
) -> AgentMessagePacket:
    _ = request.inbound(grant)
    return signed_message_packet(
        sign,
        AgentMessageScope(
            grant.cluster, grant.source, grant.audience, grant.target, grant.generation
        ),
        action=MACHINE_LOOKUP if lookup else MACHINE_SUBMIT,
        body=request.wire(),
    )


def authenticate_machine_schedule(
    trust: ClusterTrust,
    packet: AgentMessagePacket,
    grant: MachineScheduleGrant,
    *,
    node: str,
    target: PlacementPrefix,
) -> MachineScheduleSend:
    envelope = packet.envelope
    if envelope.action not in {MACHINE_SUBMIT, MACHINE_LOOKUP} or packet.placement:
        raise PeerContractError(
            "machine schedule peer request has an invalid action or source proof"
        )
    peer = authenticate_peer(
        trust, envelope, audience_node=node, action=envelope.action, body=packet.body
    )
    if (peer.cluster_id, peer.node_id, peer.audience_node, peer.agent, peer.generation) != (
        grant.cluster,
        grant.source,
        grant.audience,
        grant.target,
        grant.generation,
    ):
        raise PeerContractError("machine schedule peer differs from the approved source or target")
    if (target.cluster_id, target.agent, target.owner_node, target.generation) != (
        grant.cluster,
        grant.target,
        node,
        grant.generation,
    ):
        raise PeerContractError("machine schedule peer requires current target placement")
    request = MachineScheduleSend.model_validate_json(packet.body)
    if request.wire() != packet.body:
        raise PeerContractError("machine schedule request is not canonical")
    _ = request.inbound(grant)
    return request


def verify_machine_schedule_ack(
    trust: ClusterTrust,
    grant: MachineScheduleGrant,
    request: MachineScheduleSend,
    attempt: AgentMessagePacket,
    reply: AgentMessagePacket,
) -> AckBody:
    peer = authenticate_peer(
        trust, reply.envelope, audience_node=grant.source, action=MACHINE_ACK, body=reply.body
    )
    if reply.placement or (peer.node_id, peer.agent, peer.generation) != (
        grant.audience,
        grant.target,
        grant.generation,
    ):
        raise PeerContractError("machine schedule receipt uses another target placement")
    ack = AckBody.decode(reply.body)
    if (ack.attempt, ack.digest, ack.receipt_generation) != (
        attempt.attempt_digest,
        request_digest(request.inbound(grant)),
        grant.generation,
    ):
        raise PeerContractError("machine schedule receipt differs from the attempted delivery")
    return ack
