# meiva:link mmhr/domain/inbox/README.md

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from typing import Final, Protocol

from base.agents.messages.inbound_images import inbound_image_uploads
from base.api_contracts.conversation.inbox.inbox_delivery import (
    DEFAULT_INBOX_DELIVERY,
    HOST_SCHEDULE_PREFIX,
    InboxDelivery,
)
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.runtime.agent.identity import parse_agent_uuid
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

__all__ = [
    "MESSAGE_REFUSALS",
    "AgentMovingError",
    "DeliveryReceipt",
    "DeliveryResult",
    "EmptyMessageError",
    "HostFacts",
    "HostWake",
    "InboundRequest",
    "Insert",
    "MessageNotDeliveredError",
    "MessageRefusedError",
    "MessageTooLargeError",
    "NotCurrentHostError",
    "OperationKey",
    "OperationKeyConflictError",
    "OriginPrincipal",
    "PrincipalNotAuthorizedError",
    "Replay",
    "WrongTargetError",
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

    def is_host_schedule(self) -> bool:
        return self.value.startswith(HOST_SCHEDULE_PREFIX)


@dataclass(frozen=True, slots=True)
class OperationKey:
    value: str

    def __post_init__(self) -> None:
        _ = _token("operation key", self.value)


# An external MCP client without a claimed identity, on whichever host its call lands.
EXTERNAL_MCP_PRINCIPAL = OriginPrincipal("external:mcp")


def machine_schedule_principal(node: str) -> OriginPrincipal:
    return OriginPrincipal(f"{HOST_SCHEDULE_PREFIX}{node}")


def host_admits(principal: OriginPrincipal, *, user: OriginPrincipal) -> bool:
    """Whether a host takes input from `principal` for an Agent it runs.

    Any Agent, external MCP client or machine schedule of a cluster member may reach the Agent; the
    peer route has already checked the cluster token and that the sender is a known cluster host.
    """
    fixed = {user, OriginPrincipal("system"), EXTERNAL_MCP_PRINCIPAL}
    return principal in fixed or principal.value.startswith(("agent:", HOST_SCHEDULE_PREFIX))


class EmptyMessageError(ValueError):
    """No turn can take the message, and it would hold up the ones after it. The sender can correct
    that, so each entry answers with this text."""

    def __init__(self) -> None:
        super().__init__("The message is empty: it needs text or an attached file.")


@dataclass(frozen=True, slots=True)
class InboundRequest:
    agent: uuid.UUID
    principal: OriginPrincipal
    operation_key: OperationKey
    kind: InboxKind
    content: str
    payload_json: str | None = None
    delivery: InboxDelivery = DEFAULT_INBOX_DELIVERY

    def __post_init__(self) -> None:
        _ = parse_agent_uuid(self.agent)
        object.__setattr__(self, "kind", InboxKind(self.kind))
        if self.kind is InboxKind.RETIRED:
            raise ValueError("a retired message type is not accepted")
        object.__setattr__(self, "delivery", InboxDelivery(self.delivery))
        files = False
        if self.kind is not InboxKind.HARNESS_HANDOFF and self.payload_json is not None:
            payload = object_of(json.loads, self.payload_json)
            if not is_object_dict(payload):
                raise ValueError("inbound payload must be an object")
            _ = inbound_image_uploads(payload)
            files = bool(payload.get("attachments"))
        self.require_content(self.content, files=files)

    @staticmethod
    def require_content(content: str, *, files: bool = False) -> None:
        if not content.strip() and not files:
            raise EmptyMessageError


def request_digest(request: InboundRequest) -> str:
    canonical = json.dumps(
        [str(request.agent), request.content, request.payload_json],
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


class MessageNotDeliveredError(RuntimeError):
    """A send did not return a receipt; the message says whether it can have been delivered."""


class MessageRefusedError(MessageNotDeliveredError):
    """The target's Host refused the message itself, so sending it again fails the same way."""


@dataclass(frozen=True, slots=True)
class Insert:
    digest: str


@dataclass(frozen=True, slots=True)
class Replay:
    receipt: DeliveryReceipt


@dataclass(frozen=True, slots=True)
class HostFacts:
    agent: uuid.UUID
    principal_authorized: bool


class WrongTargetError(ValueError): ...


class NotCurrentHostError(RuntimeError): ...


class AgentMovingError(NotCurrentHostError):
    """The Agent takes no writes while it moves; the message says where and what to do."""


class PrincipalNotAuthorizedError(PermissionError): ...


class MessageTooLargeError(ValueError): ...


# What a send raises when the message itself is refused, so that sending it again cannot help.
MESSAGE_REFUSALS: Final = (
    MessageRefusedError,
    MessageTooLargeError,
    EmptyMessageError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)


def require_inbound_authority(request: InboundRequest, *, facts: HostFacts) -> None:
    if request.agent != facts.agent:
        raise WrongTargetError(f"this database holds agent {facts.agent}, not {request.agent}")
    if not facts.principal_authorized:
        raise PrincipalNotAuthorizedError(request.principal.value)


def decide_inbound(existing: DeliveryReceipt | None, request: InboundRequest) -> Insert | Replay:
    digest = request_digest(request)
    if existing is not None:
        if existing.digest != digest:
            raise OperationKeyConflictError(
                f"operation key {request.operation_key.value!r} from "
                f"{request.principal.value!r} already identifies a different inbound"
            )
        return Replay(existing)
    return Insert(digest)


class HostWake(Protocol):
    def wake(self, agent: uuid.UUID) -> None: ...
