from dataclasses import dataclass
from uuid import UUID

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.daemon.schedules.occurrence import OccurrenceKey
from base.daemon.schedules.owner_definition import ScheduleWake
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.wake.schedule_manager.owner_local import OwnerScheduleConfigurationError

_REFUSED = (
    AgentFrozenError,
    NotCurrentOwnerError,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
    ValueError,
)


def machine_schedule_principal(node: str) -> OriginPrincipal:
    return OriginPrincipal(f"machine-schedule:{node}")


def _operation_key(scope: str, occurrence: OccurrenceKey) -> OperationKey:
    digest = body_digest(
        canonical_json(
            {
                "domain": "meiva.schedule-wake-delivery.v1",
                "owner": scope,
                "schedule": occurrence.schedule_id,
                "nominal_slot": occurrence.nominal_fire_at_iso,
            }
        )
    )
    return OperationKey(f"schedule-wake:{digest}")


@dataclass(frozen=True, slots=True)
class ScheduleWakeDelivery:
    writes: OwnerLocalWrites
    agent_outbox: AgentMessageDelivery | None

    def agent(self, owner: UUID, key: OccurrenceKey, wake: ScheduleWake) -> bool:
        if self.agent_outbox is None:
            raise OwnerScheduleConfigurationError("agent wake requires the owner Agent outbox")
        try:
            result = self.agent_outbox.enqueue(
                owner, wake.agent, _operation_key(f"agent:{owner}", key), wake.content, kind="chat"
            )
        except _REFUSED as exc:
            raise OwnerScheduleConfigurationError(
                "agent schedule wake is waiting for admission"
            ) from exc
        return result.receipt is not None

    def machine(self, owner: str, key: OccurrenceKey, wake: ScheduleWake) -> bool:
        principal = machine_schedule_principal(owner)
        if owner != self.writes.node.local_node:
            raise OwnerScheduleConfigurationError("machine wake requires the original node")
        try:
            _, route, _ = self.writes.read_route_snapshot(wake.agent)
            if route.owner_node != owner:
                raise NotCurrentOwnerError("machine wake target must be on the same node")
            _ = self.writes.accept(
                InboundRequest(
                    wake.agent,
                    route.generation,
                    principal,
                    _operation_key(principal.value, key),
                    "chat",
                    wake.content,
                )
            )
        except _REFUSED as exc:
            raise OwnerScheduleConfigurationError(
                "machine schedule wake is waiting for its local target"
            ) from exc
        return True
