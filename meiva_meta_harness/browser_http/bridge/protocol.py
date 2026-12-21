"""Browser transport's Bridge service port."""

from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BridgeAck,
    BridgeAckResult,
    BridgeAttachmentRead,
    BridgeAttachmentWindow,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgePage,
    BridgePull,
    BridgeWatermark,
)


class BridgeRequestError(RuntimeError):
    def __init__(
        self, status: int, code: str, message: str, *, watermark: int | None = None
    ) -> None:
        self.status = status
        self.code = code
        self.watermark = watermark
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class BridgeCredentials:
    token: str = field(repr=False)
    pairing: str = field(repr=False)


class BridgeService(Protocol):
    def pull(self, body: BridgePull, credentials: BridgeCredentials) -> Awaitable[BridgePage]: ...
    def ack(
        self, body: BridgeAck, credentials: BridgeCredentials
    ) -> Awaitable[BridgeAckResult]: ...
    def events(
        self, body: BridgeEvents, credentials: BridgeCredentials
    ) -> Awaitable[BridgeWatermark]: ...
    def hint(
        self, binding: BridgeBinding, credentials: BridgeCredentials
    ) -> Awaitable[BridgeHint]: ...
    def read_attachment(
        self, body: BridgeAttachmentRead, credentials: BridgeCredentials
    ) -> Awaitable[BridgeAttachmentWindow]: ...


def bridge_hint_key(agent_uuid: UUID) -> str:
    return f"bridge:{agent_uuid}"
