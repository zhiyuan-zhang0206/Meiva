# meiva:link base/agents/inbox/README.md

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol

__all__ = [
    "MIN_SQLITE_VERSION",
    "AgentUuid",
    "DeliveryReceipt",
    "DeliveryResult",
    "InboundRequest",
    "Insert",
    "OperationKey",
    "OperationKeyConflictError",
    "OriginPrincipal",
    "OwnerInboxWriter",
    "OwnerSupersededError",
    "OwnerWake",
    "Replay",
    "StaleOwnerRouteError",
    "WriteConnectionRejectedError",
    "accept_and_wake",
    "decide_inbound",
    "request_digest",
    "required_pragmas",
    "verify_sqlite_version",
    "verify_write_connection",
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
class AgentUuid:
    value: str

    def __post_init__(self) -> None:
        parsed = uuid.UUID(self.value)
        if parsed.version != 7 or parsed.variant != uuid.RFC_4122:
            raise ValueError(f"agent identity must be an RFC 9562 UUIDv7, got {self.value!r}")
        if str(parsed) != self.value:
            raise ValueError(f"agent identity must be canonical lowercase, got {self.value!r}")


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


@dataclass(frozen=True, slots=True)
class InboundRequest:
    agent: AgentUuid
    owner_generation: int
    principal: OriginPrincipal
    operation_key: OperationKey
    kind: str
    content: str
    payload_json: str | None = None

    def __post_init__(self) -> None:
        if self.owner_generation < 0:
            raise ValueError("owner generation must not be negative")
        _ = _token("inbound kind", self.kind)


def request_digest(request: InboundRequest) -> str:
    canonical = json.dumps(
        [request.agent.value, request.kind, request.content, request.payload_json],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    agent: AgentUuid
    generation: int
    principal: OriginPrincipal
    operation_key: OperationKey
    digest: str
    inbox_id: int


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    receipt: DeliveryReceipt
    inserted: bool


class OperationKeyConflictError(ValueError): ...


class StaleOwnerRouteError(RuntimeError):
    def __init__(self, requested: int, current: int) -> None:
        self.requested = requested
        self.current = current
        super().__init__(f"route targets generation {requested}; owner is at {current}")


class OwnerSupersededError(RuntimeError):
    def __init__(self, requested: int, current: int) -> None:
        self.requested = requested
        self.current = current
        super().__init__(f"request proves generation {requested}; this owner is at {current}")


@dataclass(frozen=True, slots=True)
class Insert:
    digest: str


@dataclass(frozen=True, slots=True)
class Replay:
    receipt: DeliveryReceipt


def decide_inbound(
    existing: DeliveryReceipt | None, request: InboundRequest, *, local_generation: int
) -> Insert | Replay:
    if request.owner_generation > local_generation:
        raise OwnerSupersededError(request.owner_generation, local_generation)
    digest = request_digest(request)
    if existing is not None:
        if existing.digest != digest:
            raise OperationKeyConflictError(
                f"operation key {request.operation_key.value!r} from "
                f"{request.principal.value!r} already identifies a different inbound"
            )
        return Replay(existing)
    if request.owner_generation < local_generation:
        raise StaleOwnerRouteError(request.owner_generation, local_generation)
    return Insert(digest)


class OwnerInboxWriter(Protocol):
    def accept(self, request: InboundRequest) -> DeliveryResult: ...

    def lookup(
        self, principal: OriginPrincipal, operation_key: OperationKey
    ) -> DeliveryReceipt | None: ...


class OwnerWake(Protocol):
    def wake(self, agent: AgentUuid) -> None: ...


def accept_and_wake(
    writer: OwnerInboxWriter, waker: OwnerWake, request: InboundRequest
) -> DeliveryResult:
    result = writer.accept(request)
    waker.wake(request.agent)
    return result


MIN_SQLITE_VERSION: Final = (3, 51, 3)

_WAL: Final = "wal"
_SYNCHRONOUS_FULL: Final = 2


class WriteConnectionRejectedError(RuntimeError): ...


def verify_sqlite_version(linked: tuple[int, int, int]) -> None:
    if linked < MIN_SQLITE_VERSION:
        floor = ".".join(map(str, MIN_SQLITE_VERSION))
        actual = ".".join(map(str, linked))
        raise WriteConnectionRejectedError(f"linked SQLite {actual} is older than {floor}")


def required_pragmas(*, darwin: bool) -> Mapping[str, str | int]:
    required: dict[str, str | int] = {"journal_mode": _WAL, "synchronous": _SYNCHRONOUS_FULL}
    if darwin:
        required["fullfsync"] = 1
        required["checkpoint_fullfsync"] = 1
    return required


def verify_write_connection(readback: Mapping[str, str | int], *, darwin: bool) -> None:
    mismatches = [
        f"{name}={readback.get(name)!r} (need {want!r})"
        for name, want in required_pragmas(darwin=darwin).items()
        if str(readback.get(name)).lower() != str(want).lower()
    ]
    if mismatches:
        raise WriteConnectionRejectedError("write connection rejected: " + ", ".join(mismatches))
