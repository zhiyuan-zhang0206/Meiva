"""What a Bridge says of the order of the items it reads."""

from collections.abc import Sequence

from base.api_contracts.host.transport.external_bridge import (
    BridgeItemRef,
    BridgePayload,
    BridgeProjection,
)


def in_order(
    record: Sequence[BridgePayload], *, after: BridgeProjection | None = None
) -> list[BridgePayload]:
    """The items of a record as a Bridge reads them: each names the one before it."""
    read: list[BridgePayload] = []
    before: BridgeItemRef | None = None if after is None else after.ref
    for payload in record:
        if isinstance(payload, BridgeProjection):
            read.append(payload.model_copy(update={"follows": before}))
            before = payload.ref
        else:
            read.append(payload)
    return read
