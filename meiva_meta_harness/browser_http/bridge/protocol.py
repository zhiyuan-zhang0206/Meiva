"""Browser transport's Bridge service port."""

from collections.abc import Awaitable
from typing import Protocol
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BridgeAck,
    BridgeAckResult,
    BridgeAttachmentRead,
    BridgeAttachmentWindow,
    BridgeBinding,
    BridgeBindings,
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


class BridgeService(Protocol):
    def read_bindings(self, token: str) -> Awaitable[BridgeBindings]: ...
    def pull(self, body: BridgePull, token: str) -> Awaitable[BridgePage]: ...
    def ack(self, body: BridgeAck, token: str) -> Awaitable[BridgeAckResult]: ...
    def events(self, body: BridgeEvents, token: str) -> Awaitable[BridgeWatermark]: ...
    def hint(self, binding: BridgeBinding, token: str) -> Awaitable[BridgeHint]: ...
    def read_attachment(
        self, body: BridgeAttachmentRead, token: str
    ) -> Awaitable[BridgeAttachmentWindow]: ...


def bridge_hint_key(agent_uuid: UUID) -> str:
    return f"bridge:{agent_uuid}"
