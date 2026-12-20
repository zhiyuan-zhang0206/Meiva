from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.host.net.peer_exchange import PeerErrorReply

from ..peer.listener import PeerRoute
from .migrate import host_db_connection
from .outbox import (
    DEFAULT_OUTBOX_BATCH_LIMIT,
    MAX_OUTBOX_BATCH_LIMIT,
    OutboxEvent,
    read_outbox_since,
)

HOST_SYNC_PATH: Final[str] = "/host-local/host-sync"
HOST_SYNC_MAX_REQUEST_BYTES: Final[int] = 16 * 1024
HOST_SYNC_MAX_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024
_JSON: Final[str] = "application/json"


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class HostSyncRequest(_Wire):
    sender_host: str
    since_seq: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=MAX_OUTBOX_BATCH_LIMIT)] = DEFAULT_OUTBOX_BATCH_LIMIT


class HostSyncEvent(_Wire):
    seq: Annotated[int, Field(ge=0)]
    kind: str
    entity_key: str
    payload_json: str
    updated_at: str

    @classmethod
    def from_event(cls, event: OutboxEvent) -> Self:
        return cls(
            seq=event.seq,
            kind=event.kind,
            entity_key=event.entity_key,
            payload_json=event.payload_json,
            updated_at=event.updated_at,
        )

    def event(self) -> OutboxEvent:
        return OutboxEvent(
            seq=self.seq,
            kind=self.kind,
            entity_key=self.entity_key,
            payload_json=self.payload_json,
            updated_at=self.updated_at,
        )


class HostSyncReply(_Wire):
    host: Annotated[str, Field(min_length=1)]
    events: tuple[HostSyncEvent, ...]
    head_seq: Annotated[int, Field(ge=0)]


def _read_outbox_page(
    db_path: Path, *, since_seq: int, limit: int, timeout_s: float
) -> tuple[tuple[OutboxEvent, ...], int]:
    with host_db_connection(db_path, timeout_s=timeout_s, read_only=True) as conn:
        return read_outbox_since(conn, since_seq=since_seq, limit=limit)


def host_sync_peer_route(
    db_path: Path, *, local_host: str, is_known_host: Callable[[str], bool], timeout_s: float = 5.0
) -> PeerRoute:
    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        try:
            request = HostSyncRequest.model_validate_json(raw)
        except ValidationError:
            return (
                400,
                PeerErrorReply(error="invalid host-sync request").model_dump_json().encode(),
                _JSON,
            )
        if request.sender_host == local_host or not is_known_host(request.sender_host):
            return (
                403,
                PeerErrorReply(error="host-sync sender is not another known host")
                .model_dump_json()
                .encode(),
                _JSON,
            )
        events, head_seq = await asyncio.to_thread(
            _read_outbox_page,
            db_path,
            since_seq=request.since_seq,
            limit=request.limit,
            timeout_s=timeout_s,
        )
        reply = HostSyncReply(
            host=local_host,
            events=tuple(HostSyncEvent.from_event(event) for event in events),
            head_seq=head_seq,
        )
        return 200, reply.model_dump_json().encode("utf-8"), _JSON

    return PeerRoute(
        path=HOST_SYNC_PATH,
        handler=handler,
        limit=HOST_SYNC_MAX_REQUEST_BYTES,
    )
