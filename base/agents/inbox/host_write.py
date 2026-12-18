# meiva:link base/agents/inbox/README.md

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from typing import Protocol

from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.generation import PLACEMENT_GENERATION, require_generation_zero
from base.cluster.authority.peer_contract.authority import AuthorityStatus

__all__ = [
    "AgentFrozenError",
    "DeliveryReceipt",
    "DeliveryResult",
    "HostFacts",
    "HostInboxWriter",
    "HostWake",
    "InboundRequest",
    "Insert",
    "LegacyOperatorRetryError",
    "NotCurrentHostError",
    "NotHomeError",
    "OperationKey",
    "OperationKeyConflictError",
    "OriginPrincipal",
    "PrincipalNotAuthorizedError",
    "Replay",
    "StaleHostRouteError",
    "UnprovenFutureHostError",
    "WrongTargetError",
    "accept_and_wake",
    "decide_inbound",
    "inbox_operation_id",
    "request_digest",
    "require_inbound_authority",
]

_MAX_TOKEN = 256
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _token(name: str, value: str) -> str:
    if not value or value != value.strip():
        raise ValueError(f"{name} must be non-empty without surrounding whitespace")
    if len(value) > _MAX_TOKEN:
        raise ValueError(f"{name} exceeds {_MAX_TOKEN} characters")
    if _CONTROL.search(value):
        raise ValueError(f"{name} contains a control character")
    return value


@dataclass(frozen=True, slots=True)
class OriginPrincipal:
    value: str

    def __post_init__(self) -> None:
        _ = _token("origin principal", self.value)


@dataclass(frozen=True, slots=True)
class OperationKey:
    value: str

    def __post_init__(self) -> None:
        _ = _token("operation key", self.value)


# An external MCP client without a claimed identity, on whichever host its call lands.
EXTERNAL_MCP_PRINCIPAL = OriginPrincipal("external:mcp")


def machine_schedule_principal(node: str) -> OriginPrincipal:
    return OriginPrincipal(f"machine-schedule:{node}")


@dataclass(frozen=True, slots=True)
class InboundRequest:
    agent: uuid.UUID
    routed_generation: int
    principal: OriginPrincipal
    operation_key: OperationKey
    kind: str
    content: str
    payload_json: str | None = None

    def __post_init__(self) -> None:
        _ = parse_agent_uuid(self.agent)
        if self.routed_generation < 0:
            raise ValueError("host generation must not be negative")
        _ = _token("inbound kind", self.kind)


def request_digest(request: InboundRequest) -> str:
    canonical = json.dumps(
        [str(request.agent), request.kind, request.content, request.payload_json],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def inbox_operation_id(agent: uuid.UUID, principal: OriginPrincipal, key: OperationKey) -> str:
    identity = json.dumps(
        ["meiva.inbox-operation.v1", str(agent), principal.value, key.value],
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    agent: uuid.UUID
    generation: int
    principal: OriginPrincipal
    operation_key: OperationKey
    digest: str
    inbox_id: int

    @property
    def inbox_operation_id(self) -> str:
        return inbox_operation_id(self.agent, self.principal, self.operation_key)


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    receipt: DeliveryReceipt
    inserted: bool


class OperationKeyConflictError(ValueError): ...


class LegacyOperatorRetryError(OperationKeyConflictError): ...


class StaleHostRouteError(RuntimeError):
    def __init__(self, requested: int, current: int) -> None:
        self.requested = requested
        self.current = current
        super().__init__(f"route targets generation {requested}; host is at {current}")


class UnprovenFutureHostError(RuntimeError):
    def __init__(self, requested: int, current: int) -> None:
        self.requested = requested
        self.current = current
        super().__init__(
            f"route claims generation {requested} ahead of this host at {current}; reject and re-route"
        )


@dataclass(frozen=True, slots=True)
class Insert:
    digest: str


@dataclass(frozen=True, slots=True)
class Replay:
    receipt: DeliveryReceipt


@dataclass(frozen=True, slots=True)
class HostFacts:
    agent: uuid.UUID
    status: AuthorityStatus | None
    principal_authorized: bool


class WrongTargetError(ValueError): ...


class NotCurrentHostError(RuntimeError): ...


class NotHomeError(NotCurrentHostError):
    """`not_home`: this node is not the agent's host; `host_node` names it when this node knows."""

    def __init__(self, agent: uuid.UUID, host_node: str | None) -> None:
        self.agent = agent
        self.host_node = host_node
        where = "an unknown host" if host_node is None else f"host {host_node}"
        super().__init__(f"agent {agent} is not home here; it lives on {where}")


class AgentFrozenError(RuntimeError): ...


class PrincipalNotAuthorizedError(PermissionError): ...


def require_inbound_authority(request: InboundRequest, *, facts: HostFacts) -> int:
    if request.agent != facts.agent:
        raise WrongTargetError(f"this database holds agent {facts.agent}, not {request.agent}")
    if facts.status is AuthorityStatus.FROZEN:
        raise AgentFrozenError(f"agent {facts.agent} is frozen for transfer; retry later")
    if facts.status is not AuthorityStatus.ACTIVE:
        raise NotCurrentHostError(f"agent {facts.agent} has no active host here; re-route")
    if not facts.principal_authorized:
        raise PrincipalNotAuthorizedError(request.principal.value)
    require_generation_zero(request.routed_generation)
    return PLACEMENT_GENERATION


def decide_inbound(
    existing: DeliveryReceipt | None, request: InboundRequest, *, host_generation: int
) -> Insert | Replay:
    digest = request_digest(request)
    if existing is not None:
        if existing.digest != digest:
            raise OperationKeyConflictError(
                f"operation key {request.operation_key.value!r} from "
                f"{request.principal.value!r} already identifies a different inbound"
            )
        return Replay(existing)
    if request.routed_generation < host_generation:
        raise StaleHostRouteError(request.routed_generation, host_generation)
    return Insert(digest)


class HostInboxWriter(Protocol):
    def accept(self, request: InboundRequest) -> DeliveryResult: ...


class HostWake(Protocol):
    def wake(self, agent: uuid.UUID) -> None: ...


def accept_and_wake(
    writer: HostInboxWriter, waker: HostWake, request: InboundRequest
) -> DeliveryResult:
    result = writer.accept(request)
    waker.wake(request.agent)
    return result
