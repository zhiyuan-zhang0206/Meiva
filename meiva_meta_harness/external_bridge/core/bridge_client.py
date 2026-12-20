"""Outbound, generation-scoped daemon transport."""

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    MAX_BRIDGE_BATCH,
    PAIRING_HEADER,
    AdmissionReceipt,
    BridgeAck,
    BridgeAckResult,
    BridgeBinding,
    BridgeEvent,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgePull,
    BridgeWatermark,
)
from base.host.boundary.untyped import object_of


class EventConflictError(RuntimeError):
    def __init__(self, watermark: int) -> None:
        super().__init__(f"Bridge event sequence disagrees with Host watermark {watermark}")
        self.watermark = watermark


@dataclass(frozen=True, slots=True)
class BridgeClient:
    url: str
    binding: BridgeBinding
    token: Callable[[], str]
    pairing: str = field(repr=False)
    http: httpx.AsyncClient

    def __post_init__(self) -> None:
        parsed = urlsplit(self.url)
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/") != "/bridge/v1"
        ):
            raise ValueError("Bridge URL must be HTTPS (or loopback HTTP) at /bridge/v1")

    def _url(self, path: str) -> str:
        return self.url.rstrip("/").removesuffix("/bridge/v1") + path

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token()}",
            PAIRING_HEADER: self.pairing,
            "Content-Type": "application/json",
        }

    def _scope(self) -> dict[str, object]:
        return self.binding.model_dump(include=set(BridgeBinding.model_fields))

    async def _post(self, path: str, body: BridgeBinding) -> httpx.Response:
        return await self.http.post(
            self._url(path), headers=self._headers(), content=body.model_dump_json(), timeout=15
        )

    async def pull(self, cursor: int, *, limit: int = MAX_BRIDGE_BATCH) -> BridgePage:
        query = BridgePull.model_validate({**self._scope(), "cursor": cursor, "limit": limit})
        response = await self._post(BRIDGE_PULL, query)
        _ = response.raise_for_status()
        return BridgePage.model_validate_json(response.content)

    async def ack(self, item: BridgeInboxItem, receipt: AdmissionReceipt) -> None:
        query = BridgeAck.model_validate(
            {
                **self._scope(),
                **item.model_dump(exclude={"delivery_mode"}),
                "receipt": receipt,
            }
        )
        response = await self._post(BRIDGE_ACK, query)
        _ = response.raise_for_status()
        _ = BridgeAckResult.model_validate_json(response.content)

    async def events(self, events: list[BridgeEvent]) -> int:
        query = BridgeEvents.model_validate({**self._scope(), "events": events})
        response = await self._post(BRIDGE_EVENTS, query)
        if response.status_code == 409:
            conflict = object_of(response.json)
            match conflict:
                case {"code": "event_gap" | "event_conflict", "watermark": int() as watermark}:
                    if events[0].seq != watermark + 1:
                        raise EventConflictError(watermark)
                case _:
                    pass
        _ = response.raise_for_status()
        return BridgeWatermark.model_validate_json(response.content).watermark

    async def hints(self) -> AsyncGenerator[BridgeHint]:
        query = {key: str(value) for key, value in self._scope().items()}
        async with self.http.stream(
            "GET",
            self._url(BRIDGE_HINTS),
            params=query,
            headers={**self._headers(), "Accept": "text/event-stream"},
            timeout=35,
        ) as response:
            _ = response.raise_for_status()
            data: list[str] = []
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data.append(line.removeprefix("data:").removeprefix(" "))
                elif not line and data:
                    hint = BridgeHint.model_validate_json("\n".join(data))
                    if (hint.binding_id, hint.generation) != (
                        self.binding.binding_id,
                        self.binding.generation,
                    ):
                        raise ValueError("Bridge stream changed binding scope")
                    data.clear()
                    yield hint
