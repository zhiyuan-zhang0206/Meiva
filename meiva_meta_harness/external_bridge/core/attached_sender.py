"""Direct keyed send for an ordinary Antigravity inbox."""

import asyncio
import fcntl
from collections.abc import Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import AdmissionReceipt
from base.api_contracts.host.self_capability import ClientInboxMessage
from meiva_meta_harness.external_bridge.core.mcp_client import (
    McpRpcError,
    McpStreamableClient,
)

_PAGE_SIZE = 50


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

    async def _submit(self, item: ClientInboxMessage) -> None:
        # Delimited, local app identity and durable operation distinguish an A-to-B-to-A binding.
        key = sha256(
            "\0".join(
                (Harness.ANTIGRAVITY.value, self._cascade(), self._binding(), item.operation_id)
            ).encode()
        ).hexdigest()[:32]
        _ = await self.send(item.content, key)
        receipt = AdmissionReceipt(provider=Harness.ANTIGRAVITY.value, native_key=key)
        await self.mcp.ack_client_inbox(item.id, receipt=receipt)

    async def sweep(self) -> None:
        after = 0
        while True:
            page = await self.mcp.get_inbox(after_id=after, limit=_PAGE_SIZE)
            for item in page:
                if not isinstance(item, ClientInboxMessage):
                    raise McpRpcError("Expected a paired client inbox row")
                if item.id <= after:
                    raise ValueError("Client inbox page is out of order")
                await self._submit(item)
                after = item.id
            if len(page) < _PAGE_SIZE:
                return

    async def _serve_inbox(self, agent: str) -> None:
        while True:
            try:
                async with aclosing(self.mcp.watch_inbox(agent)) as hints:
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
