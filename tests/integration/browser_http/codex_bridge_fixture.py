"""Run the real local claim and Bridge routes against temporary Host databases."""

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

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvent,
    BridgeEvents,
    BridgeProjection,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of
from base.lm.harness.codex.daemon_peer import DaemonPeer, daemon_peer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.tests.fake_daemon import THREAD
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    ROOT,
    CapabilityHost,
    capability_host,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaimResult,
    BridgeClientCredentials,
    BridgeGrant,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.bridge_routes import (
    bridge_routes,
    daemon_credentials,
)
from meiva_meta_harness.browser_http.contracts.routes import (
    BRIDGE_ADMIN_CLIENTS,
    BRIDGE_ADMIN_GRANTS,
    BRIDGE_ADMIN_REVOKE,
    MCP_LOCAL,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender
from meiva_meta_harness.external_bridge.core.codex_socket import connect_codex_socket
from meiva_meta_harness.external_bridge.core.codex_state import open_codex_state

_GATEWAY_BEARER = "test-user-bearer"
_NATIVE = {"provider": "codex", "native_session_id": THREAD}
_OBJ = TypeAdapter(dict[str, object])
_NOW = datetime(2026, 12, 20, tzinfo=UTC)


class _Backend:
    async def caller_exists(self, agent_uuid: str) -> bool:
        return agent_uuid == str(ROOT)

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return False

    async def create_subscription(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("Local bridge does not create webhook subscriptions")

    async def delete_subscription(self, *args: object, **kwargs: object) -> bool:
        raise AssertionError("Local bridge does not delete webhook subscriptions")


class Wire(httpx.ASGITransport):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.events: list[BridgeEvent] = []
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

    async def operator(self, route: str, payload: dict[str, object]) -> httpx.Response:
        response = await self.client.post(
            route, headers={"Authorization": f"Bearer {_GATEWAY_BEARER}"}, json=payload
        )
        return response.raise_for_status()

    async def provision(self) -> tuple[BridgeClientCredentials, BridgeGrant]:
        creds = BridgeClientCredentials.model_validate_json(
            (await self.operator(BRIDGE_ADMIN_CLIENTS, {"agent_uuid": str(ROOT)})).content
        )
        grant = BridgeGrant.model_validate_json(
            (
                await self.operator(BRIDGE_ADMIN_GRANTS, {"client_id": creds.client_id, **_NATIVE})
            ).content
        )
        return creds, grant

    async def claim(self, creds: BridgeClientCredentials, grant: BridgeGrant) -> BridgeClaimResult:
        response = await self.client.post(
            MCP_LOCAL,
            headers={"Authorization": f"Bearer {creds.model_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "claim_identity",
                    "arguments": {
                        "agent_uuid": str(ROOT),
                        **_NATIVE,
                        "claim_grant": grant.claim_grant,
                        "operation_key": "codex-test-claim",
                        "label": "Codex Bridge",
                    },
                },
            },
        )
        result = _OBJ.validate_python(
            _OBJ.validate_json(response.raise_for_status().content)["result"]
        )
        assert result.get("isError") is not True, result
        return BridgeClaimResult.model_validate_json(
            _OBJ.dump_json(_OBJ.validate_python(result["structuredContent"]))
        )

    async def revoke(self, binding: BridgeBinding) -> None:
        _ = await self.operator(BRIDGE_ADMIN_REVOKE, {"binding_id": binding.binding_id})

    def inbox(self, text: str, mode: InboxDelivery = InboxDelivery.QUEUE) -> int:
        return self.host.writes.accept(
            InboundRequest(
                ROOT, OriginPrincipal("user"), OperationKey(text), "chat", text, delivery=mode
            )
        ).receipt.inbox_id

    def projections(self, scope: BridgeBinding) -> list[BridgeProjection]:
        with self.host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
            page = TimelineStoreV4().read_page(conn, limit=100)
        return [
            BridgeProjection(
                provider_turn_id=item.meta.provider_turn_id or "turn",
                provider_item_id=item.item_id,
                position=int(item.seq),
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
                    "SELECT inbox_id, provider, native_key FROM host_client_admission ORDER BY inbox_id"
                ).fetchall
            )
            return TypeAdapter(list[tuple[int, str, str]]).validate_python(rows, strict=True)

    def sender(
        self,
        scope: BridgeBinding,
        path: Path,
        credentials: tuple[BridgeClientCredentials, BridgeGrant],
        *,
        correct_uid: bool = True,
    ) -> CodexSender:
        creds, grant = credentials
        bridge = BridgeClient(
            "http://localhost/bridge/v1",
            scope,
            lambda: creds.daemon_token,
            grant.pairing,
            self.client,
        )

        def peer(sock: socket.socket) -> DaemonPeer:
            identity = daemon_peer(sock)
            self.peers.append(identity)
            return identity

        def session(wake: asyncio.Event) -> DesktopSession:
            connect = partial(
                connect_codex_socket,
                path,
                uid=os.geteuid() if correct_uid else os.geteuid() + 1,
                peer=peer,
                make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
            )
            return DesktopSession(scope.native_session_id, DaemonAppServer(connect), wake)

        state = open_codex_state(self.directory / f"{scope.binding_id}.db", scope, darwin=False)
        return CodexSender(bridge, state, session)


def _ignore_change(_agent: UUID) -> None:
    pass


def host_fixture(tmp_path: Path) -> HostFixture:
    host = capability_host(tmp_path)
    gate = host.writes.node.commit_gate
    seeds = count()
    store = BridgeIdentityStore(
        host.db,
        False,
        lambda: _NOW,
        lambda: f"bridge-test-{next(seeds):032d}",
        gate,
        {ROOT: Harness.CODEX},
    )
    with host.writes.local_turn_transaction(ROOT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    hub = EventHub(clock=lambda: _NOW)
    service = HostBridgeProtocol(host.writes, *daemon_credentials(store))
    app = FastAPI()
    app.include_router(
        bridge_routes(
            store,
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
