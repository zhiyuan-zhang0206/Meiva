"""Host-owned Bridge daemon service and its commit boundary."""

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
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
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, SenderLookup
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import RecordHome
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from .events import (
    apply_events,
    latest_applied_model,
)
from .inbox import (
    acknowledge,
    inbox_watermark,
    read_inbox_attachment,
    read_inbox_page,
)


@dataclass(frozen=True, slots=True)
class HostBridgeProtocol:
    writes: HostLocalWrites
    authenticate: Callable[[str], None]
    authorize: Callable[[BridgeBinding], None]
    bindings: Callable[[], list[BridgeBinding]]
    books: RecordedCallBooks
    clock: Callable[[], datetime]
    sender_lookup: SenderLookup | None = None
    notify: Callable[[UUID], None] | None = None
    on_model_observed: Callable[[UUID, str | None, str | None], bool] | None = None

    async def read_bindings(self, token: str) -> BridgeBindings:
        def read() -> BridgeBindings:
            self.authenticate(token)
            return BridgeBindings(bindings=self.bindings())

        return await asyncio.to_thread(read)

    @contextmanager
    def _transaction(
        self, binding: BridgeBinding, token: str, *, write: bool
    ) -> Generator[Connection]:
        self.authenticate(token)
        try:
            # Revoke takes the same Host commit gate. The binding check stays
            # inside that gate until the inbox or event transaction has committed.
            with self.writes.local_turn_transaction(binding.agent_uuid, write=write) as (
                conn,
                state,
            ):
                if not state.writable:
                    raise BridgeRequestError(
                        403, "binding_forbidden", "Bridge requires its writable Host"
                    )
                self.authorize(binding)
                yield conn
        except NotCurrentHostError as error:
            raise BridgeRequestError(
                403, "binding_forbidden", "Bridge Agent is unavailable"
            ) from error

    async def pull(self, body: BridgePull, token: str) -> BridgePage:
        def read() -> BridgePage:
            with self._transaction(body, token, write=True) as conn:
                return read_inbox_page(conn, body, self.sender_lookup)

        return await asyncio.to_thread(read)

    async def ack(self, body: BridgeAck, token: str) -> BridgeAckResult:
        def write() -> BridgeAckResult:
            with self._transaction(body, token, write=True) as conn:
                return acknowledge(conn, body)

        result = await asyncio.to_thread(write)
        if not result.already_acked and self.notify is not None:
            self.notify(body.agent_uuid)
        return result

    async def events(self, body: BridgeEvents, token: str) -> None:
        def write() -> None:
            with self._transaction(body, token, write=True) as conn:
                apply_events(conn, body, body.events)

        await asyncio.to_thread(write)
        observed_model = latest_applied_model(body.events)
        if observed_model is not None and self.on_model_observed is not None:
            _ = await asyncio.to_thread(
                self.on_model_observed, body.agent_uuid, observed_model[0], observed_model[1]
            )
        await self._book_calls(body)
        if self.notify is not None:
            self.notify(body.agent_uuid)

    async def _book_calls(self, body: BridgeEvents) -> None:
        match body.provider:
            case "claude_code" | "codex" | "antigravity" as harness:
                home = RecordHome(harness, body.record_home)
            case _:
                return
        await self.books.book(
            body.agent_uuid, home, [body.native_session_id], fallback_model=None, now=self.clock()
        )

    async def hint(self, binding: BridgeBinding, token: str) -> BridgeHint:
        def read() -> BridgeHint:
            with self._transaction(binding, token, write=False) as conn:
                return BridgeHint(
                    binding_id=binding.binding_id, inbox_watermark=inbox_watermark(conn)
                )

        return await asyncio.to_thread(read)

    async def read_attachment(
        self, body: BridgeAttachmentRead, token: str
    ) -> BridgeAttachmentWindow:
        def read() -> BridgeAttachmentWindow:
            with self._transaction(body, token, write=False) as conn:
                return read_inbox_attachment(conn, body)

        return await asyncio.to_thread(read)
