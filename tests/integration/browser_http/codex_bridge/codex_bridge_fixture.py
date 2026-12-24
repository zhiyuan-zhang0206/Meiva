"""Run the real Bridge routes and one bound Codex thread against temporary Host databases."""

import asyncio
import os
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from itertools import count
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvents,
    BridgePayload,
    BridgeProjection,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of
from base.lm.harness.codex.daemon_peer import DaemonPeer, daemon_peer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.tests.fake_daemon import THREAD
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    ROOT,
    CapabilityHost,
    capability_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaim,
    BridgeClaimResult,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.migrate import host_db_connection
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.bridge_routes import (
    bridge_credentials,
    bridge_routes,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import set_runner
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.contracts.routes import BRIDGE_ADMIN_REVOKE
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.codex_reading import CodexReading
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender
from meiva_meta_harness.external_bridge.core.codex_socket import (
    CodexServer,
    connect_codex_socket,
)

_GATEWAY_BEARER = "test-user-bearer"
_LOCAL_TOKEN = "test-machine-token"  # noqa: S105
_CLAIM = BridgeClaim(provider="codex", native_session_id=THREAD, label="Codex Bridge")
_NOW = datetime(2026, 12, 20, tzinfo=UTC)


class _Backend:
    async def caller_exists(self, agent_uuid: str) -> bool:
        return agent_uuid == str(ROOT)

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return False

    async def record_contact(self, agent_uuid: str) -> None:
        raise AssertionError(f"Local bridge records no contact for {agent_uuid}")

    async def create_subscription(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("Local bridge does not create webhook subscriptions")

    async def delete_subscription(self, *args: object, **kwargs: object) -> bool:
        raise AssertionError("Local bridge does not delete webhook subscriptions")


class Wire(httpx.ASGITransport):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.events: list[BridgePayload] = []
        self.drop_ack = False
        self.ack_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if response.is_success and request.url.path == BRIDGE_EVENTS:
            self.events.extend(BridgeEvents.model_validate_json(request.content).events)
        if response.is_success and request.url.path == BRIDGE_ACK:
            self.ack_calls += 1
            if self.drop_ack:
                self.drop_ack = False
                await response.aclose()
                raise httpx.ReadError("Dropped committed ACK response", request=request)
        return response


@dataclass
class HostFixture:
    client: httpx.AsyncClient
    host: CapabilityHost
    identity: BridgeIdentityStore
    wire: Wire
    directory: Path
    peers: list[DaemonPeer] = field(default_factory=list)

    def bind(self) -> BridgeBinding:
        with host_db_connection(self.identity.host_db, darwin=False) as conn:
            self.identity.bind(conn, ROOT, _CLAIM)
        binding = self.identity.active_binding(ROOT)
        assert binding is not None
        return binding

    async def revoke(self, binding: BridgeBinding) -> None:
        response = await self.client.post(
            BRIDGE_ADMIN_REVOKE,
            headers={"Authorization": f"Bearer {_GATEWAY_BEARER}"},
            json={"binding_id": binding.binding_id},
        )
        _ = response.raise_for_status()

    def inbox(self, text: str, mode: InboxDelivery = InboxDelivery.QUEUE) -> int:
        return self.host.writes.accept(
            InboundRequest(
                ROOT,
                OriginPrincipal("user"),
                OperationKey(text),
                InboxKind.USER,
                text,
                delivery=mode,
            )
        ).receipt.inbox_id

    def projections(self, scope: BridgeBinding) -> list[BridgeProjection]:
        with self.host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
            page = TimelineStoreV4().read_page(conn, limit=100)
        return [
            BridgeProjection(
                provider_turn_id=item.meta.provider_turn_id or "turn",
                provider_item_id=item.item_id,
                follows=None,
                item=TimelineItem(
                    item_id=item.item_id,
                    kind=item.kind.value,
                    payload=item.payload,
                    note_type=item.note_type,
                    note_harness=None if item.note_harness is None else item.note_harness.value,
                    source=item.source,
                    reply_mode=item.meta.reply_mode,
                    show_timestamp=item.show_timestamp,
                ),
            )
            for item in page.items
            if item.item_id.startswith(f"br:{scope.binding_id}:")
        ]

    def inbox_item(self, inbox_id: int) -> tuple[TimelineItemV4, str | None]:
        with self.host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
            item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert item is not None
            raw = object_of(
                conn.execute(
                    "SELECT source_key FROM timeline_items WHERE inbox_id = ?", (inbox_id,)
                ).fetchone
            )
            (source_key,) = TypeAdapter(tuple[str | None]).validate_python(raw, strict=True)
            return item, source_key

    def acks(self) -> list[tuple[int, str, str]]:
        with self.host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
            rows = object_of(
                conn.execute(
                    "SELECT inbox_id, provider, native_key FROM host_client_inbox_ack "
                    "WHERE provider IS NOT NULL ORDER BY inbox_id"
                ).fetchall
            )
            return TypeAdapter(list[tuple[int, str, str]]).validate_python(rows, strict=True)

    def sender(
        self,
        scope: BridgeBinding,
        path: Path,
        *,
        correct_uid: bool = True,
    ) -> CodexSender:
        machine = BridgeHost("http://localhost/bridge/v1", lambda: _LOCAL_TOKEN, self.client)
        bridge = BridgeClient(machine, scope, Path("/fixture-home"))

        def peer(sock: socket.socket) -> DaemonPeer:
            identity = daemon_peer(sock)
            self.peers.append(identity)
            return identity

        def session(path: Path, wake: asyncio.Event) -> DesktopSession:
            connect = partial(
                connect_codex_socket,
                path,
                uid=os.geteuid() if correct_uid else os.geteuid() + 1,
                peer=peer,
                make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
            )
            return DesktopSession(scope.native_session_id, DaemonAppServer(connect), wake)

        return CodexSender(
            bridge,
            self.directory / "uploads",
            CodexReading(scope.native_session_id),
            lambda: (CodexServer(path, False),),
            session,
        )


def _ignore_change(_agent: UUID) -> None:
    pass


async def _no_claims(_claim: BridgeClaim) -> BridgeClaimResult:
    raise AssertionError("The fixture binds its thread directly")


def host_fixture(tmp_path: Path) -> HostFixture:
    host = capability_host(tmp_path)
    seeds = count()
    store = BridgeIdentityStore(
        host.db,
        False,
        lambda: f"bridge-test-{next(seeds):032d}",
        host.writes.node.commit_gate,
        lambda: _LOCAL_TOKEN,
    )
    set_runner(host.writes.node.host_db, ROOT, Runner.BRIDGE)
    hub = EventHub(clock=lambda: _NOW)
    service = HostBridgeProtocol(
        host.writes,
        *bridge_credentials(store),
        store.active_bindings,
        RecordedCallBooks(host.writes, load_price_book()),
        lambda: _NOW,
    )
    app = FastAPI()
    app.include_router(
        bridge_routes(
            store,
            claim=_no_claims,
            backend=_Backend(),
            capabilities=host.service,
            gateway_digest=sha256(_GATEWAY_BEARER.encode()).hexdigest(),
            service=service,
            hub=hub,
            notify=_ignore_change,
        )
    )
    wire = Wire(app)
    return HostFixture(
        httpx.AsyncClient(transport=wire, base_url="http://localhost"), host, store, wire, tmp_path
    )
