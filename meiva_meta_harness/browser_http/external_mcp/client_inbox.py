from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from base.api_contracts.external_bridge.wire import AdmissionReceipt


@dataclass(frozen=True, slots=True)
class ClientScope:
    agent_uuid: str
    binding_id: str
    pairing: str = field(repr=False)


class ClientInbox(Protocol):
    async def selected(self, agent_uuid: str) -> bool: ...

    async def check(self, scope: ClientScope) -> None: ...

    async def pull(
        self, scope: ClientScope, cascade_id: str, *, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...

    async def ack(
        self,
        scope: ClientScope,
        cascade_id: str,
        inbox_id: int,
        *,
        receipt: AdmissionReceipt | None = None,
    ) -> Mapping[str, object]: ...

    async def publish(
        self,
        scope: ClientScope,
        cascade_id: str | None,
        content: str,
        *,
        operation_key: str | None,
        suggestions: tuple[str, ...],
        inbox_id: int | None,
        receipt: AdmissionReceipt | None,
    ) -> Mapping[str, object]: ...


def client_stream_key(agent_uuid: str, binding_id: str) -> str:
    return f"{agent_uuid}:{binding_id}"
