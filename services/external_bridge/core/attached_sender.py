"""Direct keyed send for an ordinary Antigravity inbox."""

import asyncio
import fcntl
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.inbox_delivery import StrictInboxDelivery

from .mcp_client import McpStreamableClient

_PAGE_SIZE = 50


class _InboxItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: int = Field(gt=0)
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: str = Field(min_length=1)
    delivery: StrictInboxDelivery


@contextmanager
def _exclusive(path: Path) -> Generator[None]:
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(slots=True)
class AttachedSender:
    mcp: McpStreamableClient
    lock_path: Path
    send: Callable[[str, str], Awaitable[object]]

    def _binding(self) -> str:
        binding = self.mcp.binding_id
        if not binding:
            raise ValueError("The attached sender requires a binding")
        return binding

    def _cascade(self) -> str:
        cascade = self.mcp.cascade_id
        if not cascade:
            raise ValueError("The attached sender requires a Cascade")
        return cascade

    async def _submit(self, item: _InboxItem) -> None:
        # Delimited, local app identity and durable operation distinguish an A-to-B-to-A binding.
        key = sha256(
            "\0".join(("antigravity", self._cascade(), self._binding(), item.operation_id)).encode()
        ).hexdigest()[:32]
        _ = await self.send(item.content, key)
        await self.mcp.ack_client_inbox(item.id, native_key=key)

    async def sweep(self) -> None:
        after = 0
        while True:
            page = await self.mcp.get_inbox(after_id=after, limit=_PAGE_SIZE)
            for raw in page:
                item = _InboxItem.model_validate(raw)
                if item.id <= after:
                    raise ValueError("Client inbox page is out of order")
                await self._submit(item)
                after = item.id
            if len(page) < _PAGE_SIZE:
                return

    async def _watch(self, agent: str) -> AsyncGenerator[None]:
        async with aclosing(self.mcp.iter_sse_events(agent)) as events:
            async for event in events:
                if event.event == "keepalive" or event.data.get("event_type") == "inbox_hint":
                    yield None

    async def _serve_inbox(self, agent: str) -> None:
        while True:
            try:
                await self.sweep()
                async with aclosing(self._watch(agent)) as hints:
                    async for _ in hints:
                        await self.sweep()
            except (httpx.TransportError, TimeoutError):
                # The pending inbox item keeps its key across a retried sweep.
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(1)

    async def run(self) -> None:
        agent = self.mcp.agent_uuid
        if not agent:
            raise ValueError("The attached sender requires an ordinary Agent UUID")
        with _exclusive(self.lock_path):
            await self._serve_inbox(agent)
