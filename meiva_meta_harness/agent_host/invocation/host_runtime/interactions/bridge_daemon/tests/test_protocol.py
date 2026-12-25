"""Exercise the daemon routes, Host ledger and SQL replay boundary together."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_BINDINGS,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeBindings,
    BridgeHint,
    BridgePage,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.pricing.archive import load_price_book
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    read_bridge_background,
    read_projected_status,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.tests.record_order_fixture import (
    in_order,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_AUTH = {"Authorization": "Bearer machine-token"}


class NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class _Grant:
    loop: asyncio.AbstractEventLoop
    checked: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    revoked: bool = False

    def authenticate(self, token: str) -> None:
        if f"Bearer {token}" != _AUTH["Authorization"]:
            raise BridgeRequestError(401, "unauthorized", "Invalid local Meiva token")

    def authorize(self, binding: BridgeBinding) -> None:
        if (
            self.revoked
            or binding.agent_uuid != SCOPE.agent_uuid
            or binding.binding_id != SCOPE.binding_id
            or binding.provider != SCOPE.provider
            or binding.native_session_id != SCOPE.native_session_id
        ):
            raise BridgeRequestError(403, "binding_forbidden", "Binding not authorized")
        self.calls += 1
        if self.calls == 2:
            _ = self.loop.call_soon_threadsafe(self.checked.set)


def fixture(path: Path) -> tuple[httpx.AsyncClient, HostLocalWrites, EventHub, _Grant]:
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    grant = _Grant(asyncio.get_running_loop())
    hub = EventHub(clock=lambda: datetime(2026, 12, 20, tzinfo=UTC))
    app = FastAPI()
    app.include_router(
        create_bridge_router(
            HostBridgeProtocol(
                writes,
                grant.authenticate,
                grant.authorize,
                lambda: [SCOPE],
                RecordedCallBooks(writes, load_price_book()),
                lambda: datetime(2026, 12, 20, tzinfo=UTC),
            ),
            hub,
        )
    )
    return (
        httpx.AsyncClient(
            base_url="http://host", transport=httpx.ASGITransport(app=app), headers=_AUTH
        ),
        writes,
        hub,
        grant,
    )


def accept(
    writes: HostLocalWrites,
    key: str,
    mode: InboxDelivery = InboxDelivery.STEER,
    *,
    content: str | None = None,
    origin: str = "user",
) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(origin),
            OperationKey(key),
            InboxKind.PEER if origin.startswith("agent:") else InboxKind.USER,
            key if content is None else content,
            delivery=mode,
        )
    ).receipt.inbox_id


async def post(client: httpx.AsyncClient, path: str, body: Mapping[str, object]) -> httpx.Response:
    return await client.post(path, json={**SCOPE.model_dump(mode="json"), **body})


async def page(client: httpx.AsyncClient, *, cursor: int = 0, limit: int = 100) -> BridgePage:
    reply = await post(client, BRIDGE_PULL, {"cursor": cursor, "limit": limit})
    _ = reply.raise_for_status()
    return BridgePage.model_validate_json(reply.content)


async def events(client: httpx.AsyncClient, *payloads: BridgePayload) -> httpx.Response:
    return await post(
        client,
        BRIDGE_EVENTS,
        {"record_home": "/fixture-home", "events": [p.model_dump(mode="json") for p in payloads]},
    )


def operation_id(writes: HostLocalWrites, inbox_id: int) -> str:
    """The id that the Bridge sends the message under, and the CLI records."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        match object_of(
            conn.execute(
                "SELECT inbox_operation_id FROM host_inbox WHERE id = ?", (inbox_id,)
            ).fetchone
        ):
            case (str(op_id),):
                return op_id
            case other:
                raise AssertionError(f"expected one str inbox_operation_id, got {other!r}")


def timeline_order(writes: HostLocalWrites) -> list[tuple[str, str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        found = TimelineStoreV4().read_page(conn, limit=50)
    return [(item.item_id, item.kind.value) for item in found.items]


def assistant_projection(turn_id: str, item_id: str, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        item=TimelineItem(item_id=item_id, kind="assistant_message", payload=text),
    )


@pytest.mark.parametrize(
    "override, status",
    [
        ({"cursor": "1"}, 400),
        ({"extra": True}, 400),
        ({"agent_uuid": "00000000-0000-7000-a000-00000000f022"}, 403),
        ({"native_session_id": "other"}, 403),
    ],
)
async def test_pull_enforces_schema_and_binding(
    tmp_path: Path, override: dict[str, object], status: int
) -> None:
    client, *_ = fixture(tmp_path)
    async with client:
        assert (await post(client, BRIDGE_PULL, override)).status_code == status


async def test_every_route_requires_the_machine_token(tmp_path: Path) -> None:
    client, *_ = fixture(tmp_path)
    scope = SCOPE.model_dump(mode="json")
    wrong = {"Authorization": "Bearer model"}
    async with client:
        twice = [*_AUTH.items(), ("Authorization", "Bearer second")]
        assert (await client.post(BRIDGE_PULL, json=scope, headers=twice)).status_code == 400
        for path, headers in ((BRIDGE_ACK, {"Authorization": ""}), (BRIDGE_PULL, wrong)):
            assert (await client.post(path, json=scope, headers=headers)).status_code == 401
        assert (await client.get(BRIDGE_BINDINGS, headers=wrong)).status_code == 401
        feed = await client.get(BRIDGE_BINDINGS)
        assert BridgeBindings.model_validate_json(feed.content).bindings == [SCOPE]
        bad = await client.get(BRIDGE_HINTS, params={**scope, "unexpected": "bad"})
        assert bad.status_code == 400


async def test_a_retired_message_type_is_never_offered(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    retired, kept = accept(writes, "old"), accept(writes, "new")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("UPDATE host_inbox SET kind = 'retired' WHERE id = ?", (retired,))
    async with client:
        assert [item.inbox_id for item in (await page(client)).items] == [kept]


async def test_an_idle_bridge_is_not_woken_by_a_quiet_notice_alone(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    quiet = _quiet_notice(writes, "quiet-one")
    async with client:
        assert (await events(client, BridgeStatus(status="idle"))).status_code == 204
        assert (await page(client)).items == []

        message = accept(writes, "hello")
        result = await page(client)
        assert [item.inbox_id for item in result.items] == [quiet, message]

        # A running session takes a quiet notice like any steer input.
        assert (await events(client, BridgeStatus(status="running"))).status_code == 204
        second = _quiet_notice(writes, "quiet-two")
        result = await page(client)
        assert [item.inbox_id for item in result.items] == [quiet, message, second]


def _quiet_notice(writes: HostLocalWrites, key: str) -> int:
    return writes.store_notice(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey(key),
            InboxKind.SYSTEM_NOTICE,
            f"quiet notice {key}",
            payload_json=QUIET_NOTICE_PAYLOAD,
        )
    ).receipt.inbox_id


async def test_pull_rescans_pending_and_ack_commits_receipt_atomically(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    ids = [accept(writes, key) for key in ("first", "second", "third")]
    async with client:
        gap = await post(client, BRIDGE_PULL, {"cursor": ids[-1] + 1})
        assert (gap.status_code, gap.json()["code"], gap.json()["watermark"]) == (
            409,
            "cursor_gap",
            ids[-1],
        )
        first_page = await page(client, limit=2)
        assert [item.inbox_id for item in first_page.items] == ids[:2]
        assert first_page.next_cursor == ids[1]
        assert [item.inbox_id for item in (await page(client, cursor=ids[1])).items] == ids[2:]
        first, second = first_page.items
        ack = first.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        receipt = {"provider": "antigravity", "native_key": "native-first"}
        ack["receipt"] = receipt
        assert (await post(client, BRIDGE_ACK, {**ack, "operation_id": "other"})).status_code == 409
        assert (await post(client, BRIDGE_ACK, ack)).json() == {"already_acked": False}
        assert (await post(client, BRIDGE_ACK, ack)).json() == {"already_acked": True}
        assert (
            await post(client, BRIDGE_ACK, {**ack, "receipt": {**receipt, "native_key": "changed"}})
        ).status_code == 409
        other = {
            **second.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json"),
            "receipt": receipt,
        }
        assert (await post(client, BRIDGE_ACK, other)).status_code == 409
        assert [item.inbox_id for item in (await page(client)).items] == ids[1:]


async def test_running_bridge_holds_queue_after_steer_until_idle(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        assert (await events(client, BridgeStatus(status="running"))).status_code == 204
        before = accept(writes, "queued-before", InboxDelivery.QUEUE)
        assert (await page(client)).items == []
        steer = accept(writes, "steering")
        after = accept(writes, "queued-after", InboxDelivery.QUEUE)
        result = await page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in result.items] == [
            (before, InboxDelivery.QUEUE),
            (steer, InboxDelivery.STEER),
        ]
        assert (await events(client, BridgeStatus(status="idle"))).status_code == 204
        assert [item.inbox_id for item in (await page(client)).items] == [before, steer, after]


async def test_events_reject_unknown_fields(tmp_path: Path) -> None:
    client, *_ = fixture(tmp_path)
    invalid = {
        "kind": "projection",
        "provider_turn_id": "turn",
        "provider_item_id": "item",
        "item": {"item_id": "item", "kind": "agent_chat", "payload": "reply", "extra": 1},
    }
    async with client:
        assert (
            await post(client, BRIDGE_EVENTS, {"record_home": "/fixture-home", "events": [invalid]})
        ).status_code == 400


async def test_a_record_item_read_under_another_turn_stays_one_row(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    item = TimelineItem(item_id="h7.0.0", kind="assistant_message", payload="reply")
    async with client:
        for turn in ("turn-1", "turn-2"):
            reading = BridgeProjection(
                provider_turn_id=turn, provider_item_id="h7.0.0", follows=None, item=item
            )
            assert (await events(client, reading)).status_code == 204
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_of(conn.execute("SELECT item_id, turn_id FROM timeline_items").fetchall)
    assert rows == [(f"br:{SCOPE.binding_id}:h7.0.0", f"br:{SCOPE.binding_id}:turn-2")]


async def test_a_joined_record_row_without_an_input_id_stays_joined(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    inbox_id = accept(writes, "sent")
    item = TimelineItem(item_id="h9.0.0", kind="user_message", payload="sent")
    async with client:
        recorded = BridgeProjection(
            provider_turn_id="turn-1",
            provider_item_id="h9.0.0",
            follows=None,
            input_key=operation_id(writes, inbox_id),
            item=item,
        )
        assert (await events(client, recorded)).status_code == 204
        again = recorded.model_copy(update={"input_key": None})
        assert (await events(client, again)).status_code == 204
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_of(conn.execute("SELECT item_id FROM timeline_items").fetchall)
    assert rows == [(f"inbox:{inbox_id}",)]


async def test_an_item_that_does_not_say_what_it_follows_is_refused(tmp_path: Path) -> None:
    """A Bridge of an older release sends it again once it is restarted on the new one."""
    client, writes, _hub, _grant = fixture(tmp_path)
    item = assistant_projection("turn-1", "item-1", "a reply").model_dump(mode="json")
    del item["follows"]
    async with client:
        batch = {"record_home": "/fixture-home", "events": [item]}
        assert (await post(client, BRIDGE_EVENTS, batch)).status_code == 400
    assert timeline_order(writes) == []


async def test_an_item_the_timeline_refuses_is_accepted_and_logged_without_its_content(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    lines: list[str] = []
    sink = logger.add(lines.append, level="ERROR", diagnose=False)

    def projection(kind: TimelineItemKind, text: str) -> BridgeProjection:
        item = TimelineItem(item_id="item-1", kind=kind.value, payload=text)
        return BridgeProjection(
            provider_turn_id="turn-1", provider_item_id="item-1", follows=None, item=item
        )

    try:
        async with client:
            first = projection(TimelineItemKind.ASSISTANT_MESSAGE, "private one")
            assert (await events(client, first)).status_code == 204
            changed = projection(TimelineItemKind.REASONING, "private two")
            following = assistant_projection("turn-1", "item-2", "the next one")
            read = in_order([following], after=first)
            assert (await events(client, changed, *read)).status_code == 204
    finally:
        logger.remove(sink)
    assert [kind for _, kind in timeline_order(writes)] == [
        "assistant_message",
        "system_note",
        "assistant_message",
    ]
    logged = "".join(lines)
    assert "item kind=reasoning turn=turn-1 item=item-1" in logged
    assert "ItemConflictError" in logged
    assert "private" not in logged


async def test_stream_reports_the_inbox_watermark_and_stops_after_revoke(tmp_path: Path) -> None:
    client, writes, hub, grant = fixture(tmp_path)
    inbox_id = accept(writes, "pending-before-reconnect")
    query = {
        "agent_uuid": str(SCOPE.agent_uuid),
        "binding_id": SCOPE.binding_id,
        "provider": SCOPE.provider,
        "native_session_id": SCOPE.native_session_id,
    }
    async with client, asyncio.timeout(5):
        stream = asyncio.create_task(client.get(BRIDGE_HINTS, params=query))
        _ = await grant.checked.wait()
        grant.revoked = True
        hub.nudge(bridge_hint_key(AGENT))
        response = await stream
        assert response.status_code == 200
        [data] = [line.removeprefix("data: ") for line in response.text.splitlines() if line]
        hint = BridgeHint.model_validate_json(data)
        assert hint.inbox_watermark == inbox_id
        for path in (BRIDGE_PULL, BRIDGE_ACK, BRIDGE_EVENTS):
            match path:
                case "/bridge/v1/inbox/pull":
                    payload: dict[str, object] = {}
                case "/bridge/v1/inbox/ack":
                    payload = {
                        "inbox_id": inbox_id,
                        "operation_id": "pending",
                        "receipt": {"provider": "antigravity", "native_key": "pending"},
                    }
                case _:
                    payload = {
                        "record_home": "/fixture-home",
                        "events": [BridgeStatus(status="idle").model_dump(mode="json")],
                    }
            assert (await post(client, path, payload)).status_code == 403


def _running_background_status() -> BridgeStatus:
    return BridgeStatus(
        status="running",
        background_items=[
            BridgeBackgroundItem(
                kind="agent",
                description="Researcher (sub-1)",
                item_id="sub-1",
                working=True,
            ),
            BridgeBackgroundItem(
                kind="command",
                description="[daemon] http.server",
                item_id="cascade/task-8186",
            ),
            BridgeBackgroundItem(
                kind="schedule",
                description="cron tick",
                item_id="cascade/task-10",
                until=200.0,
            ),
        ],
    )


def _pending(writes: HostLocalWrites, *, now: float) -> tuple[BackgroundItem, ...]:
    with writes.read_agent(AGENT) as conn:
        items = read_bridge_background(conn, SCOPE.binding_id)
    return tuple(item for item in items if item.pending_at(now))


async def test_bridge_status_updates_and_expires_stored_background(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    running = _running_background_status()
    async with client:
        assert (await events(client, running)).status_code == 204
        active = _pending(writes, now=100.0)
        assert [(item.kind, item.item_id) for item in active] == [
            (BackgroundKind.AGENT, "sub-1"),
            (BackgroundKind.COMMAND, "cascade/task-8186"),
            (BackgroundKind.SCHEDULE, "cascade/task-10"),
        ]
        assert [item.item_id for item in _pending(writes, now=200.0)] == [
            "sub-1",
            "cascade/task-8186",
        ]
        assert (
            await events(client, BridgeStatus(status="idle", background_items=[]))
        ).status_code == 204
        assert _pending(writes, now=100.0) == ()


async def test_bridge_status_working_false_allows_queue_and_preserves_liveness_axes(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        event = BridgeStatus(
            status="running",
            working=False,
            background_items=[
                BridgeBackgroundItem(
                    kind="agent",
                    description="idle schedule child",
                    item_id="sub-1",
                    working=False,
                ),
                BridgeBackgroundItem(
                    kind="command",
                    description="server daemon",
                    item_id="cmd-1",
                    parent_id="sub-1",
                ),
            ],
        )
        assert (await events(client, event)).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, SCOPE.binding_id) == "idle"
        queued = accept(writes, "queued-while-active", InboxDelivery.QUEUE)
        result = await page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in result.items] == [
            (queued, InboxDelivery.QUEUE)
        ]
        pending = _pending(writes, now=100.0)
        assert [(item.item_id, item.working, item.parent_id) for item in pending] == [
            ("sub-1", False, None),
            ("cmd-1", False, "sub-1"),
        ]
        assert (await events(client, BridgeStatus(status="idle", working=True))).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, SCOPE.binding_id) == "running"
        _ = accept(writes, "steering-while-working", InboxDelivery.STEER)
        blocked = accept(writes, "queued-while-working", InboxDelivery.QUEUE)
        pulled = [item.inbox_id for item in (await page(client)).items]
        assert blocked not in pulled
        assert (
            await events(client, BridgeStatus(status="unavailable", working=False))
        ).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, SCOPE.binding_id) == "unavailable"
        assert _pending(writes, now=100.0) == ()
