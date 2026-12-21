"""Host-owned Bridge daemon service and its commit boundary."""

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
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
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, SenderLookup
from meiva_meta_harness.browser_http.bridge.protocol import BridgeCredentials, BridgeRequestError
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from .events import (
    BridgeBackgroundStore,
    append_events_with_items,
    default_bridge_prices,
    event_watermark,
    latest_applied_model,
    latest_applied_status,
    projected_status_from_bridge,
)
from .inbox import acknowledge, inbox_watermark, read_inbox_attachment, read_inbox_page


@dataclass(frozen=True, slots=True)
class HostBridgeProtocol:
    writes: HostLocalWrites
    authenticate: Callable[[str], str]
    authorize: Callable[[BridgeBinding, str, str], None]
    sender_lookup: SenderLookup | None = None
    notify: Callable[[UUID], None] | None = None
    publish_item: Callable[[UUID, TimelineItemV4], None] | None = None
    background: BridgeBackgroundStore | None = None
    prices: PriceBook = field(default_factory=default_bridge_prices)
    on_model_observed: Callable[[UUID, str | None, str | None], bool] | None = None

    def clear_background(self, agent: UUID, *, keep: tuple[str, int] | None = None) -> None:
        if self.background is not None:
            self.background.clear(agent, keep=keep)

    @contextmanager
    def _transaction(
        self, binding: BridgeBinding, credentials: BridgeCredentials, *, write: bool
    ) -> Generator[Connection]:
        daemon = self.authenticate(credentials.token)
        if not credentials.pairing:
            raise BridgeRequestError(403, "pairing_required", "Bridge pairing is required")
        try:
            # Claim and revoke take the same Host commit gate. The binding check stays
            # inside that gate until the inbox or event transaction has committed.
            with self.writes.local_turn_transaction(binding.agent_uuid, write=write) as (
                conn,
                state,
            ):
                if not state.writable:
                    raise BridgeRequestError(
                        403, "binding_forbidden", "Bridge requires its writable Host"
                    )
                self.authorize(binding, daemon, credentials.pairing)
                yield conn
        except NotCurrentHostError as error:
            raise BridgeRequestError(
                403, "binding_forbidden", "Bridge Agent is unavailable"
            ) from error

    async def pull(self, body: BridgePull, credentials: BridgeCredentials) -> BridgePage:
        def read() -> BridgePage:
            with self._transaction(body, credentials, write=True) as conn:
                return read_inbox_page(conn, body, self.sender_lookup)

        return await asyncio.to_thread(read)

    async def ack(self, body: BridgeAck, credentials: BridgeCredentials) -> BridgeAckResult:
        def write() -> BridgeAckResult:
            with self._transaction(body, credentials, write=True) as conn:
                return acknowledge(conn, body)

        result = await asyncio.to_thread(write)
        if not result.already_acked and self.notify is not None:
            self.notify(body.agent_uuid)
        return result

    async def events(self, body: BridgeEvents, credentials: BridgeCredentials) -> BridgeWatermark:
        def write() -> tuple[
            int, bool, tuple[TimelineItemV4, ...], tuple[str | None, str | None] | None
        ]:
            with self._transaction(body, credentials, write=True) as conn:
                before = event_watermark(conn, body)
                watermark, changed, items = append_events_with_items(
                    conn, body, body.events, prices=self.prices
                )
                if (
                    self.background is not None
                    and (latest_status := latest_applied_status(body.events, before)) is not None
                ):
                    _ = self.background.update(
                        body,
                        projected_status_from_bridge(latest_status),
                        latest_status.background_items,
                    )
                observed_model = latest_applied_model(body.events, before)
                return watermark, changed, items, observed_model

        watermark, changed, items, observed_model = await asyncio.to_thread(write)
        model_changed = False
        if observed_model is not None and self.on_model_observed is not None:
            model_changed = await asyncio.to_thread(
                self.on_model_observed, body.agent_uuid, observed_model[0], observed_model[1]
            )
        if self.publish_item is not None:
            for item in items:
                self.publish_item(body.agent_uuid, item)
        if (changed or model_changed) and self.notify is not None:
            self.notify(body.agent_uuid)
        return BridgeWatermark(watermark=watermark)

    async def hint(self, binding: BridgeBinding, credentials: BridgeCredentials) -> BridgeHint:
        def read() -> BridgeHint:
            with self._transaction(binding, credentials, write=False) as conn:
                return BridgeHint(
                    binding_id=binding.binding_id,
                    generation=binding.generation,
                    inbox_watermark=inbox_watermark(conn),
                    event_watermark=event_watermark(conn, binding),
                )

        return await asyncio.to_thread(read)

    async def read_attachment(
        self, body: BridgeAttachmentRead, credentials: BridgeCredentials
    ) -> BridgeAttachmentWindow:
        def read() -> BridgeAttachmentWindow:
            with self._transaction(body, credentials, write=False) as conn:
                return read_inbox_attachment(conn, body)

        return await asyncio.to_thread(read)
